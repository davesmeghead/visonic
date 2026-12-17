"""Home Assistant glue for panel configuration: one ``PanelConfigManager`` per config entry.

The manager owns the configuration engine and a cache of the values it has read back from the
panel. Entities and services never touch the engine. Every engine call goes through
``PanelConfigManager._run``, which applies the safety checks and a time limit and turns engine
errors into ``HomeAssistantError`` with a fixed, user-facing text.

Rules kept here (design section 0):

* nothing is written unless the panel is disarmed and quiet, and every refresh keeps to the
  same rule, so nothing is sent to an armed panel unless a person asked to read something;
* codes never reach the cache, a log line, a response or an error text: sensitive map entries
  are refused or left out before the engine is called;
* arming is never held up: the engine takes the integration's command lock for one attempt at
  a time (one request, or one login to logout), and the wait for the lock is limited to 10 s.
  After one of our own download sessions the lock is kept (at most 10 s) until the panel no
  longer reads as in installer or download mode, so an arm asked for meanwhile waits for the
  lock instead of reaching a panel that would drop it;
* pyvisonic's private state is read only through ``_private``: a name that is missing (a
  pyvisonic or integration version this was not written against) refuses the request with
  ``PanelNotSafe``. Checked against pyvisonic 4.1.5.

Only Ethernet (TCP stream) entries are served. For any other entry ``supported`` is False, the
synchronous getters return nothing and the operations raise ``HomeAssistantError``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
import contextlib
from datetime import UTC, datetime
import logging
from pathlib import Path
import re
import time
from typing import Any

from homeassistant.components.alarm_control_panel.const import AlarmControlPanelState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TYPE
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from ..const import CONF_PANEL_CONFIG, PARTITION_ID_WHEN_BASE  # noqa: TID252
from ..visonic_types import AlarmPanelStatus, DeviceType  # noqa: TID252
from .engine import AttemptBusy

_LOGGER = logging.getLogger(__name__)

_DATA_KEY = "visonic_panel_config"
MAP_DIR = Path(__file__).parent / "maps"

# What every refresh reads for all zones: type, location, chime and the device record fields.
# The engine reads the first three as tables without a session and the records (64 x 10 bytes
# at 0xB872) in four raw reads.
CORE_BASES = (
    "EE_ZONE_TYPE",
    "EE_ZONE_DESCRIPT",
    "EE_ZONE_CHIME",
)
# The device record fields need a download session (four raw reads for all zones), so a
# refresh does not read them: the device class comes from what the integration already knows
# (see _seed_from_coordinator). They are read for one zone after an enrol or a remove.
RECORD_BASES = (
    "EE_ZONE_RFID",
    "EE_ZONE_SUBTYPE",
    "EE_ZONE_ENROLLED",
)
CHIME_BASE = "EE_ZONE_CHIME"
ID_MASK = 0x1FFF  # the last four digits of an enrolment ID are the low 13 bits of the radio ID

OP_TIMEOUT = 60.0  # one read or one change
LONG_TIMEOUT = 300.0  # a refresh, a dump, an enrol or a remove (many panel requests)
OWN_SESSION_SETTLE = 30.0  # how long the panel may read as busy after one of our own sessions
LOCK_TIMEOUT = 10.0  # wait for the integration's command lock
RELEASE_HOLD = 10.0  # after our own session: keep the lock until the panel is out of installer mode
RELEASE_STEP = 0.5
PYVISONIC_IDLE_WAIT = 1.0  # with the lock held: how long pyvisonic may take to finish what is in flight
PYVISONIC_IDLE_STEP = 0.1
SESSION_FAILURE_LIMIT = 3  # failed session passes in a row before a setting is given up on
# coordinator.data.mode is pyvisonic's AlPanelMode name in lower case (coordinator_direct.py,
# pyvisonic py_enum.AlPanelMode). Only these two have the B0 traffic this module is proven with.
CONFIG_MODES = frozenset({"powerlink", "standard_plus"})
FIRST_REFRESH_DELAY = 90.0  # after the panel is seen connected and disarmed
RETRY_DELAY = 300.0  # after a failed background refresh
MAX_AUTO_FAILURES = 5
CORE_FRESH = 120.0  # a refresh inside this time does not read the core again
BATCH = 64  # settings per engine call when reading beyond the core
HISTORY = 20
# Settings without a proven session-less index are read in download sessions. Each session puts
# the panel into installer programming for some seconds, so a refresh opens only a few: at
# most SESSION_READS raw reads of up to 0xB0 bytes, gaps of up to SESSION_MERGE_GAP bytes read
# through. A person's refresh (button, service) may always do it; the automatic ones (the first
# after start-up, the entities' follow-up) at most once per SESSION_BUDGET seconds.
SESSION_READS = 6
SESSION_MERGE_GAP = 0xB0
SESSION_BUDGET = 3600.0

# The production engine settings (SPEC 13n, 13o). Tests run them too (test_manager.py).
ENGINE_OPTIONS: dict[str, Any] = {
    "session_gap": 10.0,  # the panel refuses a download session that follows another too closely
    "shared_line": True,  # pyvisonic (and a cloud bridge) talk on the same line
    "identify_by_index": True,  # no download session just to learn the panel type
    "command_delay": 0.2,  # the panel drops a command sent in the same instant as its login reply
}

SCOPE_ENABLED = "enabled"
SCOPE_ALL_ZONE = "all-zone-settings"
SCOPE_CORE = "core"

DEVICE_KINDS = ("zone", "keyfob", "keypad", "siren", "pendant")
ENROL_NOTE = (
    "The device is pre-enrolled. Press its enrol button, or take the battery out and put it "
    "back, so that it joins the panel."
)
_ENROL_ID = re.compile(r"(\d{3})-?(\d{4})")
# Fields of a device record. The panel writes them when a device is enrolled or removed.
_RECORD_FIELD = re.compile(r"_(RFID|ENROLLED|SUBTYPE)$")
_OPTION_TYPES = frozenset({"BYTE", "BITS", "BYTES"})
_CACHE_TYPES = _OPTION_TYPES | {"RFID"}
# BYTES (multi-byte) settings are read, never offered as an entity or written: the byte order
# of such a value is not verified on this panel.
_ENTITY_TYPES = frozenset({"BYTE", "BITS"})
BYTES_REFUSED = (
    "That setting is a multi-byte value and cannot be changed here (byte order unverified)"
)

_PROGRAMMING_STATES = frozenset({AlarmPanelStatus.INSTALLER, AlarmPanelStatus.DOWNLOADING})
_MISSING = object()

_READ_STATES = frozenset(
    {
        AlarmPanelStatus.DISARMED,
        AlarmPanelStatus.ARMED_HOME,
        AlarmPanelStatus.ARMED_AWAY,
        AlarmPanelStatus.ARMED_HOME_BYPASS,
        AlarmPanelStatus.ARMED_AWAY_BYPASS,
        AlarmPanelStatus.ARMED_HOME_INSTANT,
        AlarmPanelStatus.ARMED_AWAY_INSTANT,
    }
)

# Engine exception class name -> what the user is told. The engine's own text is never shown.
_ENGINE_ERRORS = {
    "PanelBusy": "The panel is busy. Try again in a moment",
    "PanelDenied": "The panel refused the request. It may be armed or in installer mode",
    "VerifyFailed": "The change could not be confirmed by reading it back from the panel",
    "SensitiveWrite": "That setting is protected and cannot be changed here",
    "SensitiveRead": "That setting is protected and cannot be read here",
    "UnmappedWrite": "That part of the panel's memory is not in the settings map and cannot be changed",
    "UnknownSetting": "The panel's settings map does not have that setting",
    "UnknownPanel": "There is no settings map for this panel model",
    "ZoneOccupied": "That zone already holds a device. Remove it first",
    "PanelConfigError": "The panel configuration request failed",
}


class PanelNotSafe(HomeAssistantError):
    """The panel or the integration is in a state that does not allow a configuration request."""


class PyvisonicBusy(PanelNotSafe, AttemptBusy):
    """pyvisonic has work in flight: this one attempt is refused and the engine retries it."""


def _private(obj: Any, name: str, what: str) -> Any:
    """A private attribute of the integration or pyvisonic, or ``PanelNotSafe`` when it is missing."""
    value = getattr(obj, name, _MISSING)
    if value is _MISSING:
        raise PanelNotSafe(
            f"The Visonic integration does not look as expected ({what} is missing). "
            "Panel configuration is switched off for safety"
        )
    return value


def _protocol(coordinator: Any) -> Any:
    """pyvisonic's protocol object (``coordinator._client._visonic_protocol``, pyvisonic 4.1.5)."""
    client = _private(coordinator, "_client", "the panel client")
    protocol = _private(client, "_visonic_protocol", "the pyvisonic protocol")
    if protocol is None:
        raise PanelNotSafe("The integration has no running connection to the panel")
    return protocol


def _change_count(engine: Any) -> int | None:
    """Download sessions plus B0 writes the engine has sent (both counted just before the send).

    Every write, enrol, delete and partition change goes through one of them; B0 reads do not.
    """
    if engine is None:
        return None
    stats = getattr(engine, "stats", None) or {}
    return int(stats.get("sessions", 0)) + int(stats.get("b0_writes", 0))


def _cloud_uplink(entry: Any) -> Any:
    """The PowerLink 3.1 cloud uplink of the entry when it runs one (optional, duck-typed)."""
    uplink = getattr(getattr(entry, "runtime_data", None), "cloud_uplink", None)
    if uplink is None or not callable(getattr(uplink, "hold", None)):
        return None
    return uplink


def _uplink_busy(uplink: Any) -> str | None:
    try:
        why = uplink.busy
    except Exception:  # noqa: BLE001  unknown: do not share the line
        _LOGGER.debug("panel_config: the cloud uplink busy check failed", exc_info=True)
        return "its state is unknown"
    return None if why is None else str(why)


def _uplink_call(uplink: Any, name: str, *args: Any) -> None:
    func = getattr(uplink, name, None)
    if not callable(func):
        return
    try:
        func(*args)
    except Exception:  # noqa: BLE001  never let the uplink break a configuration request
        _LOGGER.debug("panel_config: cloud uplink %s failed", name, exc_info=True)


def check_safe_to_configure(coordinator: Any, *, write: bool = True) -> None:
    """Raise ``PanelNotSafe`` unless a configuration request may go to the panel now.

    ``write=True`` (changes, enrol, remove, every refresh and the dump) needs a disarmed panel.
    ``write=False`` (one setting or one zone somebody asked to read) also runs while the panel
    is armed, but never during an alarm, an exit or entry delay, a test or installer mode.
    The integration must be in Powerlink or Standard Plus mode.
    """
    if _private(coordinator, "_stopping", "the shutdown flag") is not False:
        raise PanelNotSafe("The Visonic integration is shutting down")
    if coordinator.disable_all_panel_commands:
        raise PanelNotSafe("Panel commands are disabled (Minimal mode)")
    state = coordinator.get_panel_and_partition_state(PARTITION_ID_WHEN_BASE)
    if not state.connected:
        raise PanelNotSafe("The panel is not connected")
    data = coordinator.data
    mode = getattr(data, "mode", None) if data is not None else None
    if mode == "download":
        raise PanelNotSafe("The integration is still reading the panel's data. Try again in a minute")
    if mode not in CONFIG_MODES:
        raise PanelNotSafe(
            f"Panel configuration needs the integration in Powerlink or Standard Plus mode "
            f"(it is in {mode if isinstance(mode, str) and mode else 'an unknown'} mode)"
        )
    # pyvisonic feeds any EEPROM data it overhears into its own download while it is starting up
    downloading = _private(_protocol(coordinator), "pm_download_mode", "pyvisonic's download flag")
    if downloading is not False:
        raise PanelNotSafe("The integration is still reading the panel's data. Try again in a minute")
    panel, alarm = state.panel_state, state.alarm_state
    if panel in _READ_STATES and alarm == AlarmControlPanelState.TRIGGERED:
        raise PanelNotSafe("The panel is in alarm")
    if write:
        if panel != AlarmPanelStatus.DISARMED or alarm != AlarmControlPanelState.DISARMED:
            raise PanelNotSafe("The panel must be disarmed for this")
    elif panel not in _READ_STATES:
        raise PanelNotSafe("The panel is busy (arming, entry delay, test or installer mode)")
    if coordinator.image_download_active():
        raise PanelNotSafe("The panel is busy sending a camera image")


def pyvisonic_busy(coordinator: Any) -> str | None:
    """Why pyvisonic or the integration still has work in flight, None when it has none.

    Read from pyvisonic 4.1.5 and the integration: the send queue
    (``_send_queue``, an asyncio.PriorityQueue), the replies pyvisonic waits for
    (``pm_expected_response``), and a pending coordinator state update
    (``_coordinator_update_timer``, ``_refresh_tasks``). ``PanelNotSafe`` when any is missing.
    """
    protocol = _protocol(coordinator)
    queue = _private(protocol, "_send_queue", "pyvisonic's send queue")
    expected = _private(protocol, "pm_expected_response", "pyvisonic's expected replies")
    timer = _private(coordinator, "_coordinator_update_timer", "the coordinator update timer")
    tasks = _private(coordinator, "_refresh_tasks", "the coordinator refresh tasks")
    try:
        if not queue.empty():
            return "pyvisonic has messages waiting to be sent"
        if not isinstance(expected, (set, frozenset)):
            raise TypeError("pm_expected_response")
        if expected:
            return "pyvisonic is waiting for a reply from the panel"
        if timer is not None:
            return "the integration has a state update pending"
        me = asyncio.current_task()
        if any(task is not me and not task.done() for task in tasks):
            return "the integration is updating its state"
    except (AttributeError, TypeError):
        raise PanelNotSafe(
            "The Visonic integration does not look as expected (pyvisonic's queue state). "
            "Panel configuration is switched off for safety"
        ) from None
    return None


def _field(setting: Any) -> tuple[int, int, int]:
    """Where a setting lives. Two map entries for the same bits share one cached value."""
    return setting.addr, setting.bitoff, setting.bits


def _plain(value: Any) -> Any:
    """A value that is safe to return from a service (JSON types only)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    return str(value)


PANEL_CONFIG_OFF = "Panel configuration is turned off in the integration options"


class PanelConfigOff(HomeAssistantError):
    """The entry has not opted in to panel configuration (CONF_PANEL_CONFIG)."""


def panel_config_enabled(entry: Any) -> bool:
    """True when the entry's options turn panel configuration on (off by default)."""
    return bool((getattr(entry, "options", None) or {}).get(CONF_PANEL_CONFIG, False))


@callback
def async_get_manager(hass: HomeAssistant, entry: ConfigEntry) -> PanelConfigManager:
    """The manager of a config entry, created on first use and closed when the entry unloads.

    ``PanelConfigOff`` when the entry has not turned panel configuration on: no manager then.
    """
    if not panel_config_enabled(entry):
        raise PanelConfigOff(PANEL_CONFIG_OFF)
    store: dict[str, PanelConfigManager] = hass.data.setdefault(_DATA_KEY, {})
    manager = store.get(entry.entry_id)
    if manager is None:
        manager = store[entry.entry_id] = PanelConfigManager(hass, entry)

        @callback
        def _drop() -> None:
            store.pop(entry.entry_id, None)
            manager.close()

        entry.async_on_unload(_drop)
    return manager


class PanelConfigManager:
    """Cache, safety rules and engine access for the panel configuration of one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Set up the manager. Nothing is sent to the panel from here."""
        self.hass = hass
        self.entry = entry
        self.coordinator: Any = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
        self.supported: bool = (
            entry.data.get(CONF_TYPE) == DeviceType.ETHERNET.value and self.coordinator is not None
        )
        self.ready = False  # the core (zone tables and device records) has been read once
        self.map: Any = None  # SettingsMap, known once the panel has been identified
        self.panel: tuple[int, int] | None = None  # (panel type, revision)
        self.history: deque[dict[str, Any]] = deque(maxlen=HISTORY)

        self._values: dict[tuple[int, int, int], int] = {}  # _field(setting) -> raw value read back
        self._listeners: list[Callable[[], None]] = []
        self._interest: dict[Any, int] = {}  # Setting -> number of entities showing it
        self._unreadable: set[tuple[int, int, int]] = set()  # fields a refresh could not fill
        self._seeded: dict[int, set[tuple[int, int, int]]] = {}  # zone -> fields seeded from the coordinator
        self._session_failures: dict[tuple[int, int, int], int] = {}  # failed session passes in a row
        self._engine: Any = None
        self._given_code: bytes | None = None  # the download code last handed to the engine
        self._lock = asyncio.Lock()  # one engine call at a time
        self._strict = True  # guard mode of the engine call that holds _lock
        self._closed = False
        self._core_at: float | None = None  # monotonic time of the last core read
        self._core_stale = False  # a device change was not followed by a read of its zone
        self._auto_failures = 0
        self._session_read_at: float | None = None  # monotonic time of the last session pass
        self._deferred: set[tuple[int, int, int]] = set()  # session-only fields put off (budget, safety)
        self._engine_overrides: dict[str, Any] = {}  # tests only: clock, sleep, timeouts
        self._sleep: Callable[[float], Any] = asyncio.sleep  # the settle wait (tests use a virtual clock)
        self._monotonic: Callable[[], float] = time.monotonic  # the session budget clock
        self._timer: Callable[[], None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._unsub_coordinator: Callable[[], None] | None = None

        if self.supported:
            self._unsub_coordinator = self.coordinator.async_add_listener(self._plan_refresh)
            self._plan_refresh()

    # ------------------------------------------------------------------ listeners and interest

    @callback
    def async_add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call ``cb`` after every change of the cache. Returns the function that removes it."""
        self._listeners.append(cb)

        @callback
        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(cb)

        return _remove

    @callback
    def _notify(self) -> None:
        if self._closed:
            return
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001  one listener must not stop the others
                _LOGGER.exception("panel_config: a cache listener failed")

    @callback
    def register_interest(self, setting: Any) -> Callable[[], None]:
        """Include this setting in every refresh until the returned function is called."""
        self._interest[setting] = self._interest.get(setting, 0) + 1

        @callback
        def _remove() -> None:
            left = self._interest.get(setting, 0) - 1
            if left > 0:
                self._interest[setting] = left
            else:
                self._interest.pop(setting, None)

        return _remove

    # ------------------------------------------------------------------ cache getters (no I/O)

    def _readable(self, setting: Any) -> bool:
        """True for a setting whose value may be read into the cache: a number, never a secret."""
        return (
            setting is not None
            and setting.type in _CACHE_TYPES
            and not setting.sensitive
            and not self.map.is_sensitive(setting.addr, setting.nbytes)
        )

    def raw_value(self, setting: Any) -> int | None:
        """Last raw value read back from the panel for a setting, None when unknown."""
        if self.map is None or not self._readable(setting):
            return None
        return self._values.get(_field(setting))

    def _zone_setting(self, base: str, zone: int) -> Any:
        try:
            return self.map.zone(base, zone)
        except (KeyError, ValueError):
            return None

    def zone_record(self, zone: int) -> dict[str, Any] | None:
        """The device record of a zone (1-based), None until it has been read.

        ``state``: 0 no device, 1 enrolled, 2 pre-enrolled (3: the panel is enrolling it).
        ``enrol_id`` is the device class prefix and the last four digits held in the record.
        """
        if self.map is None:
            return None
        rfid = self._zone_setting("EE_ZONE_RFID", zone)
        if rfid is None or rfid.rf_class_addr is None:
            return None
        rf_id = self.raw_value(rfid)
        enrolled = self._zone_setting("EE_ZONE_ENROLLED", zone)
        class_field = (rfid.rf_class_addr, 0, 8)
        state_field = _field(enrolled) if enrolled is not None and self._readable(enrolled) else None
        seeded = self._seeded.get(zone, set())
        # only what was read from the panel counts here: a seed is taken again from the coordinator
        state = None if state_field is None or state_field in seeded else self._values.get(state_field)
        rf_class = None if class_field in seeded else self._values.get(class_field)
        if state is None or rf_class is None:
            # Not read from the panel (that needs a download session): take the device class
            # from the zone the integration already knows. It only lists enrolled zones. The
            # seed follows the integration: a new class replaces it, a zone that left drops it.
            known = self._class_from_coordinator(zone)
            if known is None:
                self._drop_seed(zone)
                return None
            seed: set[tuple[int, int, int]] = set()
            if rf_class is None:
                rf_class = self._values[class_field] = known
                seed.add(class_field)
            if state is None:
                state = 1
                if state_field is not None:
                    self._values[state_field] = state
                    seed.add(state_field)
            self._seeded[zone] = seed
        elif zone in self._seeded:
            del self._seeded[zone]
        info = self.map.rf_class_info(rf_class) or {}
        prefix = info.get("prefix")
        present = bool(rf_id or rf_class or state)
        return {
            "rf_class": rf_class,
            "state": state,
            "enrol_id": f"{prefix}-{rf_id & ID_MASK:04d}" if present and prefix and rf_id is not None else None,
            "class_name": info.get("name"),
        }

    def _drop_seed(self, zone: int) -> bool:
        """Forget the values seeded for a zone from the coordinator. True when there were any."""
        fields = self._seeded.pop(zone, None)
        for field in fields or ():
            self._values.pop(field, None)
        return bool(fields)

    def _sync_seeds(self) -> bool:
        """Make the seeds follow the integration (coordinator listener). True when any changed.

        A zone the integration no longer lists loses its seed; a seeded device class that the
        integration now reports differently is replaced, so entities see the new class at once.
        """
        changed = False
        for zone in list(self._seeded):
            known = self._class_from_coordinator(zone)
            if known is None:
                changed = self._drop_seed(zone) or changed
                continue
            rfid = self._zone_setting("EE_ZONE_RFID", zone) if self.map is not None else None
            if rfid is None or rfid.rf_class_addr is None:
                continue
            class_field = (rfid.rf_class_addr, 0, 8)
            if class_field in self._seeded[zone] and self._values.get(class_field) != known:
                self._values[class_field] = known
                changed = True
        return changed

    def _class_from_coordinator(self, zone: int) -> int | None:
        """The PowerMaster device class byte of an enrolled zone, as pyvisonic reported it."""
        try:
            data = self.coordinator.data
            sensor = data.zones.get(zone) if data is not None else None
            value = getattr(sensor, "sensor_type_id", None)
            if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 256:
                return value
        except Exception:  # noqa: BLE001  private shape of another module: absent means unknown
            _LOGGER.debug("panel_config: no device class for zone %s from the integration", zone, exc_info=True)
        return None

    def _zone_settings(self, zone: int) -> list[Any]:
        """Settings that apply to the device on a zone, from the cached device record."""
        record = self.zone_record(zone)
        if not record or not record["state"]:
            return []
        m = self.map

        def lookup(key: str) -> int | None:
            return self.raw_value(m.get(key))

        return [
            s
            for s in m.for_zone(zone)
            if s.options
            and s.type in _OPTION_TYPES
            and self._readable(s)
            and not _RECORD_FIELD.search(s.base)
            and m.applies(s, lookup)
        ]

    def _unread(self) -> set[tuple[int, int, int]]:
        """Fields of settings an entity shows that have no value yet and may still get one."""
        if self.map is None:
            return set()
        shown = {
            _field(s) for s in self._interest if self._readable(s) and self.map.get(s.key) is s
        }
        return shown - self._values.keys() - self._unreadable

    def _budget_free(self) -> bool:
        """An automatic refresh may open download sessions (at most once per SESSION_BUDGET)."""
        return self._session_read_at is None or self._monotonic() - self._session_read_at >= SESSION_BUDGET

    def _up_to_date(self) -> bool:
        """True when the background refresh has nothing to do.

        Settings put off for the session budget only count once the budget allows a session.
        """
        if not self.ready or self._core_stale:
            return False
        unread = self._unread()
        if unread - self._deferred:
            return False
        return not (unread & self._deferred and self._budget_free())

    def zone_settings(self, zone: int) -> list[Any]:
        """Settings worth showing for a zone's device class. Empty until the first refresh."""
        if not self.ready:
            return []
        return [s for s in self._zone_settings(zone) if s.type in _ENTITY_TYPES]

    def panel_settings(self) -> list[Any]:
        """Panel level settings worth showing: not sensitive, with a list of options."""
        if self.map is None:
            return []
        return [
            s
            for s in self.map
            if s.device is None and s.show and s.options and s.type in _ENTITY_TYPES and self._readable(s)
        ]

    def device_settings(self, kind: str, number: int) -> list[Any]:
        """Settings of a keypad, siren, keyfob or pendant worth showing. Empty until the first refresh.

        A condition on the device's own subtype does not hide a setting while the subtype is
        not known (it is in the device record, read only in a download session).
        """
        if not self.ready or kind == "zone":
            return []
        m = self.map

        def lookup(key: str) -> int | None:
            return self.raw_value(m.get(key))

        def applies(setting: Any) -> bool:
            if m.applies(setting, lookup):
                return True
            return any(lookup(key) is None and "SUBTYPE" in key for key, _ in setting.show_if)

        return [
            s
            for s in m.for_device(kind, number)
            if s.options
            and s.type in _ENTITY_TYPES
            and self._readable(s)
            and not _RECORD_FIELD.search(s.base)
            and applies(s)
        ]

    def diagnostics(self) -> dict[str, Any]:
        """State for diagnostics. Never holds a code: sensitive settings are not cached or set."""
        return {
            "supported": self.supported,
            "ready": self.ready,
            "panel": list(self.panel) if self.panel else None,
            "cached_values": len(self._values),
            "interest": len(self._interest),
            "background_failures": self._auto_failures,
            "deferred_session_reads": len(self._deferred),
            "engine": _plain(None if self._engine is None else self._engine.stats),
            "history": list(self.history),
        }

    # ------------------------------------------------------------------ engine access

    def _require_supported(self) -> None:
        if not self.supported:
            raise HomeAssistantError(
                "Panel configuration needs an Ethernet (TCP) connection to the panel"
            )
        if self._closed:
            raise HomeAssistantError("Panel configuration is not available (the entry was unloaded)")

    @contextlib.asynccontextmanager
    async def _session_guard(self):
        """Hold the integration's command lock for one attempt, after a safety check.

        The engine enters this around every single attempt (one request and its reply, or one
        login to logout). Its waits between attempts happen with the lock free, so arming is
        never held up for longer than one attempt. With the lock held, pyvisonic must have
        nothing in flight (``pyvisonic_busy``); if it still has after a short wait the attempt
        is refused as busy and the engine tries again after its backoff.

        After an attempt that was a download session the lock is kept until the panel reads
        as out of installer / download mode (at most RELEASE_HOLD s, see ``_hold_after_session``).
        """
        lock = _private(self.coordinator, "_command_lock", "the integration's command lock")
        if not isinstance(lock, asyncio.Lock):
            raise PanelNotSafe(
                "The Visonic integration does not look as expected (its command lock). "
                "Panel configuration is switched off for safety"
            )
        try:
            async with asyncio.timeout(LOCK_TIMEOUT):
                await lock.acquire()
        except TimeoutError:
            raise PanelNotSafe("The alarm integration is busy with another panel command") from None
        engine = self._engine
        sessions = None if engine is None else engine.session_count
        changes = _change_count(engine)
        uplink = _cloud_uplink(self.entry)
        held = False
        try:
            self._check_safe_after_own_session()
            await self._await_pyvisonic_idle()
            if uplink is not None:
                # no await between the busy check and the hold: the cloud cannot slip in
                if (why := _uplink_busy(uplink)) is not None:
                    raise PyvisonicBusy(f"The cloud uplink is busy: {why}")
                try:
                    uplink.hold(True)
                except Exception:  # noqa: BLE001
                    raise PyvisonicBusy("The cloud uplink could not be held") from None
                held = True
            yield
        finally:
            try:
                if engine is not None and engine.session_count != sessions:
                    await self._hold_after_session()
            finally:
                try:
                    if uplink is not None:
                        if _change_count(engine) != changes:
                            # the panel settings may have changed: the cloud's next download goes to the panel
                            _uplink_call(uplink, "expire_download_cache", "panel configuration used the panel")
                        if held:
                            _uplink_call(uplink, "hold", False)
                finally:
                    lock.release()

    async def _await_pyvisonic_idle(self) -> None:
        """With the command lock held: wait up to PYVISONIC_IDLE_WAIT s for pyvisonic to be idle.

        pyvisonic's own traffic does not take the command lock, so a keep-alive or a state
        update may be in flight. Short ones are waited out; ``PyvisonicBusy`` (the engine
        counts it as one failed attempt) when it is still busy.
        """
        waited = 0.0
        while (why := pyvisonic_busy(self.coordinator)) is not None:
            _LOGGER.debug("panel_config: waiting for the integration (%.1fs): %s", waited, why)
            if waited >= PYVISONIC_IDLE_WAIT:
                raise PyvisonicBusy(f"The alarm integration is busy: {why}")
            await self._sleep(PYVISONIC_IDLE_STEP)
            waited += PYVISONIC_IDLE_STEP

    async def _hold_after_session(self) -> None:
        """Keep the command lock after one of our own sessions until the panel is out of installer mode.

        A download session leaves the panel in installer programming for some seconds. An arm
        sent then would be refused by the panel; waiting for the lock it is sent once the panel
        is back. Also waits while a coordinator state update is pending, so a state that
        predates the session does not end the wait. Capped at RELEASE_HOLD seconds, and
        skipped while the integration is shutting down or the entry unloads (that needs the lock).
        """
        deadline = self._monotonic() + RELEASE_HOLD
        while self._monotonic() < deadline:
            if self._closed or getattr(self.coordinator, "_stopping", True) is not False:
                return
            try:
                state = self.coordinator.get_panel_and_partition_state(PARTITION_ID_WHEN_BASE)
                data = self.coordinator.data
                programming = state.panel_state in _PROGRAMMING_STATES or (
                    data is not None and getattr(data, "mode", None) == "download"
                )
                pending = getattr(self.coordinator, "_coordinator_update_timer", None) is not None
            except Exception:  # noqa: BLE001  unknown state: let go of the lock
                return
            if not programming and not pending:
                return
            await self._sleep(RELEASE_STEP)

    def _check_safe_after_own_session(self) -> None:
        """The guard's safety check. Shortly after one of OUR OWN download sessions, a refusal for
        installer or download mode is a retryable busy, not a hard stop.

        Seen live (17 Dec 2026): the panel can read disarmed for the settle wait and report
        installer mode a moment later, so the guard refused the next step of the same operation.
        An armed panel or an alarm is never turned into a retry.
        """
        try:
            check_safe_to_configure(self.coordinator, write=self._strict)
        except PanelNotSafe as err:
            if isinstance(err, PyvisonicBusy) or not self._settling_after_own_session():
                raise
            raise PyvisonicBusy(f"The panel is still settling after a configuration session ({err})") from None

    def _settling_after_own_session(self) -> bool:
        """True within OWN_SESSION_SETTLE of our own session while the panel reads installer or
        download mode, not armed and not in alarm. Anything unexpected counts as False."""
        engine = self._engine
        since = engine.seconds_since_session() if engine is not None else None
        if since is None or since >= OWN_SESSION_SETTLE:
            return False
        try:
            state = self.coordinator.get_panel_and_partition_state(PARTITION_ID_WHEN_BASE)
            return state.panel_state in (AlarmPanelStatus.INSTALLER, AlarmPanelStatus.DOWNLOADING) and (
                state.alarm_state == AlarmControlPanelState.DISARMED
            )
        except Exception:  # noqa: BLE001  fail closed
            return False

    async def _await_settled(self) -> None:
        """After one of OUR OWN download sessions, wait for the panel to read as safe again.

        A session (enrol, remove, a raw read) leaves the panel in installer programming for some
        seconds, and the integration then reports it as not disarmed. Without this wait the
        next step of the same operation (the read-back, the partition write) would be refused
        by the safety check. Only waits when the engine ended a session in the last
        OWN_SESSION_SETTLE seconds. The engine awaits this before every attempt, before it opens
        its link, so neither the command lock nor a TCP connection is held while waiting.
        Returns at once when the integration is stopping or the manager is closed (the guard
        then refuses).
        """
        engine = self._engine
        if engine is None:
            return
        while (since := engine.seconds_since_session()) is not None and since < OWN_SESSION_SETTLE:
            if self._closed or getattr(self.coordinator, "_stopping", True) is not False:
                return
            try:
                check_safe_to_configure(self.coordinator, write=self._strict)
            except PanelNotSafe:
                await self._sleep(1.0)
            else:
                return

    def _new_engine(self, download_code: bytes | None) -> Any:
        from .engine import PanelConfigEngine  # noqa: PLC0415

        host = self.entry.data[CONF_HOST]
        port = int(self.entry.data[CONF_PORT])
        return PanelConfigEngine(
            host,
            port,
            map_dir=MAP_DIR,
            logger=_LOGGER,
            session_guard=self._session_guard,
            settle=self._await_settled,
            download_code=download_code,
            **{**ENGINE_OPTIONS, **self._engine_overrides},
        )

    def _pyvisonic_download_code(self) -> bytes | None:
        """The download code pyvisonic holds, when it is known to be the panel's (ha_glue.md 4.2).

        pyvisonic 4.1.5 keeps it as 4 hex digits in ``download_code`` and sets
        ``download_code_user_set`` when the user gave it or the panel reported it; before
        that it may be a default or a guess, which is not used. None then: the engine reads
        it through B0 index 0x0F. The value is never logged or quoted.
        """
        protocol = _protocol(self.coordinator)
        trusted = _private(protocol, "download_code_user_set", "pyvisonic's download code flag")
        code = _private(protocol, "download_code", "pyvisonic's download code")
        if trusted is not True:
            return None
        if not isinstance(code, str) or not re.fullmatch(r"[0-9A-Fa-f]{4}", code):
            raise PanelNotSafe("pyvisonic's download code is not in the expected form")
        # the hex string in wire order (pyvisonic sends it with bytearray.fromhex)
        return bytes.fromhex(code)

    async def _run(
        self,
        op: str,
        call: Callable[[Any], Any],
        *,
        strict: bool,
        timeout: float = OP_TIMEOUT,
        touched: list[str] | None = None,
    ) -> Any:
        """Run one engine call. This is the only place the glue touches the engine.

        ``strict`` is the guard mode (see ``check_safe_to_configure``): it is checked here and
        again, with the command lock held, before every attempt the engine makes.
        ``touched`` gets an entry once the engine has been called, so the caller can tell a
        refusal from a failure that may have reached the panel.
        """
        self._require_supported()
        try:
            check_safe_to_configure(self.coordinator, write=strict)
        except PanelNotSafe:
            # the next operation straight after one of ours: wait out the installer mode we caused
            if not self._settling_after_own_session():
                raise
            await self._await_settled()
            check_safe_to_configure(self.coordinator, write=strict)
        try:
            async with asyncio.timeout(timeout):
                async with self._lock:
                    self._require_supported()
                    code = self._pyvisonic_download_code()
                    if self._engine is None:
                        self._engine = self._new_engine(code)
                    elif code is not None and code != self._given_code:
                        self._engine.set_download_code(code)
                    if code is not None:
                        self._given_code = code
                    self._strict = strict
                    if touched is not None:
                        touched.append(op)
                    return await call(self._engine)
        except HomeAssistantError:
            raise
        except TimeoutError:
            raise HomeAssistantError(
                f"Panel configuration {op} timed out. The panel link is busy or not answering"
            ) from None
        except Exception as err:  # noqa: BLE001  every engine fault becomes a clear message
            names = [cls.__name__ for cls in type(err).__mro__]
            if "PanelConfigError" in names:
                # the engine's own text: operation, address and reason, never a value
                _LOGGER.warning("panel_config: %s failed: %s: %s", op, names[0], err)
            else:
                _LOGGER.warning("panel_config: %s failed (%s)", op, names[0])
            for name in names:
                if name in _ENGINE_ERRORS:
                    raise HomeAssistantError(_ENGINE_ERRORS[name]) from None
            if isinstance(err, OSError):
                raise HomeAssistantError("Could not reach the panel over the network link") from None
            if isinstance(err, (ValueError, LookupError)):
                raise HomeAssistantError(
                    "The request does not fit this panel (no such device, or a value out of range)"
                ) from None
            raise HomeAssistantError(f"Panel configuration {op} failed ({names[0]})") from None

    async def _async_map(self, strict: bool) -> Any:
        """The settings map of this panel. The first call asks the panel what it is.

        The engine parses the map file in a worker thread, never in the event loop.
        """
        self._require_supported()
        if self.map is None:

            async def identify(engine: Any) -> tuple[Any, Any]:
                return await engine.identify(), engine.settings_map

            (ptype, rev), loaded = await self._run("identify", identify, strict=strict)
            if loaded is None:
                raise HomeAssistantError(_ENGINE_ERRORS["UnknownPanel"])
            self.panel = (int(ptype), int(rev))
            self.map = loaded
        return self.map

    @contextlib.contextmanager
    def _logged(self, op: str, **detail: Any):
        """Record one operation in the diagnostics history (callers only pass non-sensitive data)."""
        entry: dict[str, Any] = {
            "time": datetime.now(UTC).isoformat(timespec="seconds"),
            "op": op,
            **detail,
        }
        started = time.monotonic()
        try:
            yield entry
        except HomeAssistantError as err:
            entry["ok"] = False
            entry["error"] = str(err)
            raise
        except BaseException as err:
            entry["ok"] = False
            entry["error"] = type(err).__name__
            raise
        else:
            entry["ok"] = True
        finally:
            entry["seconds"] = round(time.monotonic() - started, 1)
            self.history.append(entry)

    # ------------------------------------------------------------------ reading

    def _store(self, settings: Iterable[Any], values: dict[str, Any]) -> None:
        for setting in settings:
            value = values.get(setting.key)
            if isinstance(value, int) and not isinstance(value, bool):
                field = _field(setting)
                self._values[field] = value
                self._deferred.discard(field)
                for seeded in self._seeded.values():  # a value read from the panel is no seed
                    seeded.discard(field)

    async def _fetch(
        self, settings: Iterable[Any], *, strict: bool, batch: int | None = None, sessions: bool = True
    ) -> int:
        """Read settings from the panel into the cache. Returns how many were read.

        Sensitive settings and non-numbers are left out before the engine is called. The engine
        reads what has a proven index without a session and the rest in raw reads of at most
        0xB0 bytes that never include a sensitive byte. With ``batch`` the work is cut into
        several engine calls, so a change can get in between and what was read is kept if a
        later call fails. With ``sessions=False`` nothing that needs a download session is read
        (not even as the fallback of a busy B0 read).

        Chime is always read for all zones in one call. pyvisonic overhears the panel's reply
        to a chime table read and replaces its own chime list with it. A reply for only some
        zones leaves that list short, and pyvisonic then holds back sensor updates until it has
        read the list again itself (pyvisonic.md 2.3).
        """
        m = self.map
        # the engine answers by key: of a key the map lists twice only the first entry is read
        wanted = {s for s in settings if self._readable(s) and m.get(s.key) is s}
        chime: list[Any] = []
        if any(s.base == CHIME_BASE for s in wanted):
            chime = [
                s
                for zone in m.device_numbers("zone")
                if self._readable(s := self._zone_setting(CHIME_BASE, zone)) and m.get(s.key) is s
            ]
            wanted -= set(chime)
        rest = sorted(wanted, key=lambda s: (s.addr, s.bitoff))
        if batch is None:
            parts = [chime + rest]
        else:
            parts = [chime, *(rest[i : i + batch] for i in range(0, len(rest), batch))]
        count = 0
        for part in parts:
            if not part:
                continue
            options: dict[str, Any] = {} if sessions else {"allow_session": False}
            values = await self._run(
                "read", lambda e, p=part: e.read_settings(p, **options), strict=strict, timeout=LONG_TIMEOUT
            )
            self._store(part, values)
            if not sessions and any(s.key not in values and self._sessionless(s) for s in part):
                # a B0 read that stayed busy: without the session fallback it must not pass as read
                raise HomeAssistantError(_ENGINE_ERRORS["PanelBusy"])
            count += len(part)
        return count

    def _sessionless(self, setting: Any) -> bool:
        """True when the engine reads this setting through a B0 index, without a download session."""
        if self._engine is None:
            return False
        try:
            return not self._engine.needs_session(setting)
        except Exception:  # noqa: BLE001  unknown means: needs a session
            return False

    async def _session_pass(self, settings: list[Any], *, requested: bool) -> int:
        """Read settings that need a download session, in as few sessions as possible.

        At most SESSION_READS raw reads; what does not fit, or is put off because the budget or
        the panel does not allow a session now, is kept in ``_deferred`` (read later, never
        given up on). Returns how many settings were read.
        """
        m = self.map
        wanted = [s for s in dict.fromkeys(settings) if self._readable(s) and m.get(s.key) is s]
        if not wanted:
            return 0
        fields = {_field(s) for s in wanted}
        if not requested and not self._budget_free():
            self._deferred |= fields
            _LOGGER.debug("panel_config: %d setting(s) wait for the hourly session budget", len(wanted))
            return 0
        try:
            check_safe_to_configure(self.coordinator, write=True)
        except PanelNotSafe:
            self._deferred |= fields
            return 0
        engine = self._engine
        # What has no value yet goes first, so a cap never starves the same settings twice.
        part: list[Any] = []
        room = SESSION_READS
        for group in (
            [s for s in wanted if _field(s) not in self._values],
            [s for s in wanted if _field(s) in self._values],
        ):
            plan = engine.plan_reads(group, SESSION_MERGE_GAP)[: max(room, 0)] if group else []
            room -= len(plan)
            part += [s for s in group if any(a <= s.addr and s.end <= a + n for a, n in plan)]
        # put off: only what still has no value (a value read before stays as it is)
        self._deferred |= fields - {_field(s) for s in part} - self._values.keys()
        before = engine.session_count
        # Any attempt uses up the automatic budget, so a failing one is not repeated every minute.
        self._session_read_at = self._monotonic()
        try:
            values = await self._run(
                "read",
                lambda e: e.read_settings(part, merge_gap=SESSION_MERGE_GAP),
                strict=True,
                timeout=LONG_TIMEOUT,
            )
        except PanelNotSafe as err:  # refused for safety: put off, not counted as a failure
            self._deferred |= {_field(s) for s in part}
            _LOGGER.info("panel_config: settings that need a download session were put off: %s", err)
            return 0
        except HomeAssistantError as err:
            given_up = 0
            for field in {_field(s) for s in part}:
                failures = self._session_failures.get(field, 0) + 1
                if failures >= SESSION_FAILURE_LIMIT:
                    # not tried again by the automatic refresh: a person's refresh still may
                    self._session_failures.pop(field, None)
                    self._deferred.discard(field)
                    self._unreadable.add(field)
                    given_up += 1
                else:
                    self._session_failures[field] = failures
                    self._deferred.add(field)
            _LOGGER.warning(
                "panel_config: settings that need a download session were not read: %s%s",
                err,
                f" ({given_up} given up after {SESSION_FAILURE_LIMIT} failed passes)" if given_up else "",
            )
            return 0
        _LOGGER.info(
            "panel_config: read %d setting(s) that need a download session, using %d session(s)",
            len(part), engine.session_count - before,
        )
        self._store(part, values)
        for setting in part:
            self._session_failures.pop(_field(setting), None)
        return len(part)

    def _core(self, zones: Iterable[int]) -> list[Any]:
        """The settings every refresh reads for these zones, and the switches their conditions ask about."""
        m = self.map
        zones = list(zones)
        core = [s for zone in zones for base in CORE_BASES if (s := self._zone_setting(base, zone))]
        asked = {key for zone in zones[:1] for s in m.for_zone(zone) for key, _ in s.show_if}
        return core + [s for key in asked if (s := m.get(key)) is not None and s.device is None]

    def _describe(self, setting: Any, value: Any) -> dict[str, Any]:
        """A setting and a value in a shape fit for a service response."""
        return {
            "key": setting.key,
            "name": setting.label,
            "value": _plain(value),
            "label": None if value is None else self.map.label_for(setting, value),
        }

    def _find(self, key: Any, zone: int | None = None) -> Any:
        """The Setting for a key (or a Setting). With a zone, a base key or label also works."""
        m = self.map
        setting = None
        if not isinstance(key, str):
            setting = key if key in m.settings else None
        else:
            if zone is not None:
                try:
                    setting = m.zone(key, zone)
                except KeyError:
                    setting = None
                except ValueError as err:  # the label fits several settings of the zone
                    raise HomeAssistantError(str(err)) from None
            if setting is None:
                setting = m.get(key)
                if (
                    zone is not None
                    and setting is not None
                    and setting.device is not None
                    and (setting.device.kind != "zone" or setting.device.number != zone)
                ):
                    raise HomeAssistantError(f"{setting.key} is not a setting of zone {zone}")
        if setting is None:
            raise HomeAssistantError(_ENGINE_ERRORS["UnknownSetting"])
        return setting

    def _check_zone(self, zone: Any) -> int:
        zones = self.map.device_numbers("zone")
        if isinstance(zone, bool) or not isinstance(zone, int) or zone not in zones:
            raise HomeAssistantError(f"Zone must be a number from 1 to {len(zones)}")
        return zone

    async def async_refresh(self, scope: str = SCOPE_ENABLED, *, requested: bool = False) -> dict[str, Any]:
        """Read the core and every registered setting into the cache. Needs a disarmed panel.

        ``scope``: "enabled" (core plus the settings of the entities in use), "all-zone-settings"
        (also every setting that applies to an enrolled zone) or "core".
        ``requested``: a person asked for it (the refresh button or service). Only then, or for
        the first automatic refresh and at most once an hour after that, are settings without a
        session-less index read, in a few download sessions (see ``_session_pass``).
        """
        if scope not in (SCOPE_ENABLED, SCOPE_ALL_ZONE, SCOPE_CORE):
            raise HomeAssistantError(f"Unknown refresh scope {scope!r}")
        with self._logged("refresh", scope=scope) as entry:
            m = await self._async_map(True)
            zones = m.device_numbers("zone")
            fresh = (
                scope != SCOPE_CORE
                and self.ready
                and not self._core_stale
                and self._core_at is not None
                and time.monotonic() - self._core_at < CORE_FRESH
            )
            count = 0
            try:
                async with asyncio.timeout(LONG_TIMEOUT):
                    core: list[Any] = []
                    if not fresh:
                        core = self._core(zones)
                        count += await self._fetch(core, strict=True, sessions=False)
                        self._core_at = time.monotonic()
                        self._core_stale = False
                        self.ready = True
                    if scope != SCOPE_CORE:
                        done = set(core)
                        extra = [s for s in self._interest if s not in done]
                        if scope == SCOPE_ALL_ZONE:
                            # a person asked for every zone setting: sessions as needed
                            extra += [s for zone in zones for s in self._zone_settings(zone)]
                            count += await self._fetch(extra, strict=True, batch=BATCH)
                        else:
                            # Session-less reads first. A download session puts the panel into
                            # installer programming for some seconds (seen live), so the rest
                            # is read last, in a few sessions, and only when allowed.
                            count += await self._fetch(
                                [s for s in extra if self._sessionless(s)],
                                strict=True,
                                batch=BATCH,
                                sessions=False,
                            )
                            later = [s for s in extra if not self._sessionless(s)]
                            if not requested:  # automatic: only what has no value yet
                                later = [s for s in later if _field(s) not in self._values]
                            count += await self._session_pass(later, requested=requested)
            except TimeoutError:
                raise HomeAssistantError(
                    "Reading the panel configuration took too long. Part of it was read"
                ) from None
            finally:
                entry["settings"] = count
                self._notify()
            self._auto_failures = 0
            if scope != SCOPE_CORE:
                # asked for and still not there: do not retry, unless it was only put off
                self._unreadable |= self._unread() - self._deferred
            states = {
                zone: record["state"] for zone in zones if (record := self.zone_record(zone))
            }
            return {
                "scope": scope,
                "settings_read": count,
                "core_skipped": fresh,
                "zones_enrolled": [z for z, s in states.items() if s == 1],
                "zones_pre_enrolled": [z for z, s in states.items() if s > 1],
            }

    async def async_get(self, key: str | None = None, zone: int | None = None) -> dict[str, Any]:
        """Read one setting (``key``), or a zone's device record and settings (``zone``).

        With both, ``key`` may be the base key or the label of a setting of that zone.
        Sensitive settings are refused.
        """
        with self._logged("get", key=key, zone=zone):
            m = await self._async_map(False)
            if zone is not None:
                self._check_zone(zone)
            try:
                if key:
                    setting = self._find(key, zone)
                    if setting.sensitive or m.is_sensitive(setting.addr, setting.nbytes):
                        raise HomeAssistantError(_ENGINE_ERRORS["SensitiveRead"])
                    if self._readable(setting) and m.get(setting.key) is setting:
                        await self._fetch([setting], strict=False)
                        return self._describe(setting, self.raw_value(setting))
                    # a time, a text or a phone number: returned, not cached
                    values = await self._run(
                        "get", lambda e: e.read_settings([setting]), strict=False
                    )
                    return self._describe(setting, values.get(setting.key))
                if zone is None:
                    raise HomeAssistantError("Give a setting key or a zone number")
                core = self._core([zone])
                await self._fetch(core, strict=False)
                settings = self._zone_settings(zone)
                await self._fetch([s for s in settings if s not in core], strict=False)
                return {
                    "zone": zone,
                    "record": self.zone_record(zone),
                    "settings": {s.key: self._describe(s, self.raw_value(s)) for s in settings},
                }
            finally:
                self._notify()

    async def async_dump(self) -> dict[str, Any]:
        """Every non-sensitive setting of the panel as ``{key: {value, label}}``. Slow.

        Needs a disarmed panel: most of it is read in download sessions, which an armed panel
        refuses.
        """
        with self._logged("dump") as entry:
            m = await self._async_map(True)
            raw = await self._run(
                "dump", lambda e: e.dump(include_sensitive=False), strict=True, timeout=LONG_TIMEOUT
            )
            settings: dict[str, Any] = {}
            for key, item in dict(raw).items():
                setting = m.get(key)
                if setting is None or setting.sensitive or m.is_sensitive(setting.addr, setting.nbytes):
                    continue  # never pass on anything the map does not clear
                value = item.get("value") if isinstance(item, dict) else item
                settings[str(key)] = {"value": _plain(value), "label": m.label_for(setting, value)}
            entry["count"] = len(settings)
            return {
                "panel_type": self.panel[0] if self.panel else None,
                "revision": self.panel[1] if self.panel else None,
                "count": len(settings),
                "settings": settings,
            }

    # ------------------------------------------------------------------ writing

    def _check_writable(self, setting: Any) -> None:
        if setting.sensitive or self.map.is_sensitive(setting.addr, setting.nbytes):
            raise HomeAssistantError(_ENGINE_ERRORS["SensitiveWrite"])
        if not setting.writable or _RECORD_FIELD.search(setting.base):
            raise HomeAssistantError(
                "That setting is read-only. Device records change only by enrolling or removing a device"
            )
        if setting.type == "BYTES":
            raise HomeAssistantError(BYTES_REFUSED)

    def _normalise(self, setting: Any, value: Any) -> Any:
        """The value as the map stores it: the raw number for a number or an option label.

        Refuses whatever the map does not allow, before anything is sent to the panel.
        """
        try:
            return self.map.decode(setting, self.map.encode(setting, value, bytes(setting.nbytes)))
        except (ValueError, TypeError, NotImplementedError) as err:
            raise HomeAssistantError(str(err)) from None  # map text: key, value and options only

    async def _reread(self, setting: Any) -> None:
        """After a write with an unknown outcome: forget the value, then read it again without a session.

        No download session is opened for this (the write just failed, often because the line
        or the panel was busy): a setting that needs one stays unknown until the next refresh.
        """
        self._values.pop(_field(setting), None)
        with contextlib.suppress(HomeAssistantError):
            await self._fetch([setting], strict=True, sessions=False)
        self._notify()

    async def async_set(self, setting_or_key: Any, value: Any, zone: int | None = None) -> dict[str, Any]:
        """Change one setting and verify it. ``value`` is the raw number or an option label.

        Returns ``{key, old, new, old_label, new_label, verified}``. The cache (and with it every
        entity) only changes from what the panel returned when the write was read back.
        With ``zone``, the key may be the base key or the label of a setting of that zone.
        """
        with self._logged("set") as entry:
            m = await self._async_map(True)
            if zone is not None:
                self._check_zone(zone)
            setting = self._find(setting_or_key, zone)
            entry["key"] = setting.key
            self._check_writable(setting)
            wanted = self._normalise(setting, value)
            touched: list[str] = []
            # a raw write is read, written and read back in three download sessions
            timeout = OP_TIMEOUT if self._sessionless(setting) else LONG_TIMEOUT
            try:
                result = dict(
                    await self._run(
                        "set", lambda e: e.set(setting, wanted), strict=True, timeout=timeout, touched=touched
                    )
                )
            except HomeAssistantError:
                if touched:  # the write may or may not have reached the panel
                    await self._reread(setting)
                raise
            old, new, verified = result.get("old"), result.get("new"), bool(result.get("verified"))
            if self._readable(setting) and isinstance(new, int) and not isinstance(new, bool):
                self._values[_field(setting)] = new
            out = {
                "key": setting.key,
                "old": _plain(old),
                "new": _plain(new),
                "old_label": None if old is None else m.label_for(setting, old),
                "new_label": None if new is None else m.label_for(setting, new),
                "verified": verified,
            }
            entry.update(old=out["old"], new=out["new"], verified=verified)
            _LOGGER.info(
                "panel_config: %s changed from %s to %s (verified: %s)",
                setting.key, out["old"], out["new"], verified,
            )
            if setting.base == CHIME_BASE:
                # the engine verified one zone: read the table for all zones (see _fetch)
                with contextlib.suppress(HomeAssistantError):
                    await self._fetch([setting], strict=True)
            self._notify()
            if verified:
                self._nudge()
            return out

    async def async_enrol(
        self,
        enrol_id: str,
        zone: int,
        *,
        zone_type: Any = None,
        location: Any = None,
        chime: Any = None,
        partitions: Iterable[int] | None = None,
    ) -> dict[str, Any]:
        """Pre-enrol a device on an empty zone. ``enrol_id`` is the number on the device ("104-6329").

        ``zone_type``, ``location`` and ``chime`` (raw number or option label) are written after
        the enrolment, which resets them. ``partitions`` is a list of partition numbers (1-3).
        The result has ``complete: False`` and ``errors`` when the device was enrolled but a
        later step did not get through.
        """
        with self._logged("enrol", zone=zone) as entry:
            m = await self._async_map(True)
            self._check_zone(zone)
            found = _ENROL_ID.fullmatch(str(enrol_id).strip())
            if not found:
                raise HomeAssistantError("The enrolment ID must look like 104-6329 (seven digits)")
            enrol_id = f"{found[1]}-{found[2]}"
            entry["enrol_id"] = enrol_id
            if found[1] == "000" or m.rf_class_for_prefix(found[1], "zone") is None:
                raise HomeAssistantError(
                    f"This panel has no zone device type {found[1]}. Only zone devices can be enrolled here"
                )
            kwargs: dict[str, Any] = {}
            for name, base, given in (
                ("zone_type", "EE_ZONE_TYPE", zone_type),
                ("location", "EE_ZONE_DESCRIPT", location),
                ("chime", "EE_ZONE_CHIME", chime),
            ):
                if given is not None:
                    kwargs[name] = self._normalise(self._find(base, zone), given)
            if partitions is not None:
                numbers = sorted({int(p) for p in partitions})
                if not numbers or numbers[0] < 1 or numbers[-1] > 3:
                    raise HomeAssistantError("Partitions must be numbers from 1 to 3")
                kwargs["partitions"] = sum(1 << (p - 1) for p in numbers)
            touched: list[str] = []
            try:
                result = await self._run(
                    "enrol",
                    lambda e: e.enrol_device(enrol_id, zone, **kwargs),
                    strict=True,
                    timeout=LONG_TIMEOUT,
                    touched=touched,
                )
            except HomeAssistantError as err:
                if not touched:
                    raise
                await self._reread_zone(zone)
                if "already holds" in str(err):
                    raise
                raise HomeAssistantError(
                    f"{err}. The device may already be enrolled on zone {zone}: check the zone and "
                    "set its partitions, type and location"
                ) from None
            out = _plain(result) if isinstance(result, dict) else {"result": _plain(result)}
            out.setdefault("zone", zone)
            out.setdefault("enrol_id", enrol_id)
            out.setdefault("note", ENROL_NOTE)
            entry["complete"] = out.get("complete")
            out["refreshed"] = await self._reread_zone(zone)
            out["record"] = self.zone_record(zone)
            return out

    async def async_remove(self, kind: str, number: int) -> dict[str, Any]:
        """Remove a device from the panel. ``kind``: zone, keyfob, keypad, siren or pendant.

        ``removed`` in the result describes what was there, which is what is needed to enrol
        it again.
        """
        kind = str(kind).strip().lower()
        with self._logged("remove", kind=kind, number=number):
            await self._async_map(True)
            if kind not in DEVICE_KINDS:
                raise HomeAssistantError(f"Device kind must be one of: {', '.join(DEVICE_KINDS)}")
            if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                raise HomeAssistantError("The device number starts at 1")
            if kind == "zone":
                self._check_zone(number)
            touched: list[str] = []
            try:
                result = await self._run(
                    "remove",
                    lambda e: e.remove_device(kind, number),
                    strict=True,
                    timeout=LONG_TIMEOUT,
                    touched=touched,
                )
            except HomeAssistantError:
                if touched and kind == "zone":
                    await self._reread_zone(number)
                raise
            out = _plain(result) if isinstance(result, dict) else {"result": _plain(result)}
            out.setdefault("kind", kind)
            out.setdefault("number", number)
            if kind == "zone" and out.get("removed"):
                # pyvisonic only reports a removal for a zone it saw enrolled since it connected
                try:
                    self.coordinator.platform_manager.delete_sensor(number)
                    self.coordinator.state_changed_callback()
                except Exception:  # noqa: BLE001  the device is gone from the panel either way
                    _LOGGER.exception("panel_config: could not remove zone %s from Home Assistant", number)
                out["refreshed"] = await self._reread_zone(number)
            self._nudge()
            return out

    async def _reread_zone(self, zone: int) -> bool:
        """Read a zone's record, type, location and chime again after a device change.

        When that fails the whole core is read again in the background.
        """
        try:
            record = [x for base in RECORD_BASES if (x := self._zone_setting(base, zone))]
            for item in record:  # drop what was seeded or read before the change
                self._values.pop(_field(item), None)
            self._seeded.pop(zone, None)
            await self._fetch(self._core([zone]) + record, strict=True)
        except HomeAssistantError as err:
            _LOGGER.warning("panel_config: could not re-read zone %s after a device change: %s", zone, err)
            self._core_stale = True
            self._auto_failures = 0
            self._plan_refresh()
            return False
        finally:
            self._notify()
        await self._whole_partition_table()
        return True

    async def _whole_partition_table(self) -> None:
        """Read the zone partition table for all zones once, for pyvisonic's benefit.

        Enrol and remove make the engine read one zone's element of that table. pyvisonic
        overhears the reply and keeps it as its whole partition list (see ``_fetch``). This
        read gives it the full list back. Nothing is cached from it.
        """
        try:
            from .frames import PARTITION_TABLES  # noqa: PLC0415

            table = PARTITION_TABLES["sensor"]
            last = len(self.map.device_numbers("zone")) - 1
            await self._run("read", lambda e: e.table_read(table, 0, last), strict=True)
        except Exception as err:  # noqa: BLE001  a courtesy read: its failure changes nothing here
            _LOGGER.debug("panel_config: partition table read failed (%s)", type(err).__name__)

    def _nudge(self) -> None:
        """Ask the running pyvisonic to re-read its zone data now and not on its 3 minute cycle.

        Private pyvisonic API (ha_glue.md section 6, option C): any failure is harmless. Chime
        needs no nudge: pyvisonic takes it from the whole-table read that follows a chime write.
        """
        try:
            from pyvisonic.py_enum import B0SubType  # noqa: PLC0415

            protocol = getattr(getattr(self.coordinator, "_client", None), "_visonic_protocol", None)
            if protocol is None:
                return
            protocol.b0_wanted.update(
                {
                    B0SubType.SENSOR_ENROL,
                    B0SubType.ZONE_NAMES,
                    B0SubType.ZONE_TYPES,
                    B0SubType.DEVICE_TYPES,
                }
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("panel_config: pyvisonic refresh nudge failed", exc_info=True)

    # ------------------------------------------------------------------ background refresh

    @callback
    def _plan_refresh(self) -> None:
        """Coordinator listener: schedule the background refresh once the panel is up and disarmed.

        The first refresh runs about 90 s after the panel is first seen connected and disarmed.
        Later ones only run when something is owed: a zone changed and was not read again, or
        an entity shows a setting that was never read (its own refresh met an armed or busy
        panel). A failed one is retried a few times. An armed, busy or disconnected panel is
        simply looked at again on the next coordinator update.
        """
        try:
            if self._sync_seeds():
                self._notify()
        except Exception:  # noqa: BLE001  a listener must never raise into the coordinator
            _LOGGER.debug("panel_config: seed pruning failed", exc_info=True)
        # a task that has ended counts as none (an eagerly started one can end before it is stored)
        running = self._task is not None and not self._task.done()
        if self._closed or self._timer is not None or running:
            return
        if self._up_to_date() or self._auto_failures >= MAX_AUTO_FAILURES:
            return
        try:
            check_safe_to_configure(self.coordinator, write=True)
        except HomeAssistantError:
            return
        except Exception:  # noqa: BLE001  a listener must never raise into the coordinator
            _LOGGER.debug("panel_config: safety check failed", exc_info=True)
            return
        delay = RETRY_DELAY if self._auto_failures else FIRST_REFRESH_DELAY
        self._timer = async_call_later(self.hass, delay, self._on_timer)

    @callback
    def _on_timer(self, _now: datetime) -> None:
        self._timer = None
        if self._closed:
            return
        self._task = self.hass.async_create_background_task(
            self._background_refresh(), "visonic panel_config refresh"
        )

    async def _background_refresh(self) -> None:
        if self._up_to_date():
            return  # the entities' own follow-up refresh, or a person, got there first
        try:
            await self.async_refresh(SCOPE_ENABLED)
        except PanelNotSafe as err:
            _LOGGER.debug("panel_config: background refresh put off: %s", err)
        except HomeAssistantError as err:
            self._auto_failures += 1
            _LOGGER.warning(
                "panel_config: background refresh failed (%s of %s): %s",
                self._auto_failures, MAX_AUTO_FAILURES, err,
            )
        except Exception as err:  # noqa: BLE001
            self._auto_failures += 1
            _LOGGER.warning("panel_config: background refresh failed (%s)", type(err).__name__)

    # ------------------------------------------------------------------ teardown

    @callback
    def close(self) -> None:
        """Stop everything: timer, background task, coordinator listener and the engine."""
        self._closed = True
        if self._timer is not None:
            self._timer()
            self._timer = None
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._unsub_coordinator is not None:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        self._listeners.clear()
        self._interest.clear()
        engine, self._engine = self._engine, None
        closer = getattr(engine, "close", None)
        if closer is not None:
            try:
                pending = closer()
                if asyncio.iscoroutine(pending):
                    self.hass.async_create_background_task(pending, "visonic panel_config close")
            except Exception:  # noqa: BLE001
                _LOGGER.debug("panel_config: engine close failed", exc_info=True)
