"""Home Assistant config entities for panel settings: selects, switches and a refresh button.

Called from guarded hooks at the end of ``select.py``, ``switch.py`` and ``button.py``
``async_setup_entry``. Nothing here talks to the panel: every value comes from the
``PanelConfigManager`` cache and every write goes through ``manager.async_set``.

* Zone entities are created once the zone is in ``coordinator.data.zones``, the manager has
  read the zone's device record and the zone's device is in the device registry.
* Keypad, siren, keyfob and pendant entities attach to the device the integration made for
  them, once it is in ``coordinator.data.device`` and in the device registry (pyvisonic
  reports these from the panel's B0 enrolment bits in powerlink mode).
* Panel entities are created once the manager has completed its first refresh.
* ``classify`` decides for every entry of the settings map: an entity description, or the
  reason it gets none (``test_coverage.py`` walks the whole map). The curated tables below say
  which settings get a friendly name and which are enabled by default. Any other setting with a
  list of options becomes a select (or a switch for a plain off/on pair) that is disabled by
  default.
* State is never optimistic: it changes only when the manager cache changes, which happens
  after a verified read-back.

No entity carries the ``visonic_device`` or ``panel`` state attributes, so the integration's own
services (bypass, X10 switch) can never be aimed at a config entity.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import re
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import CONF_TYPE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import slugify

from ..const import CONF_PANEL_CONFIG, DOMAIN  # noqa: TID252
from ..utils import (  # noqa: TID252
    create_device_unique_id,
    create_sensor_unique_id,
    getAlarmPanelUniqueIdent,
)
from .naming import clean_label, is_slug, option_map, slug_from_key

_LOGGER = logging.getLogger(__name__)

SELECT = "select"
SWITCH = "switch"
BUTTON = "button"

# Entities register their setting with the manager when they are added, which is after the
# manager's first refresh. One debounced follow-up refresh reads the settings that refresh
# did not cover (everything outside the zone type, location and chime tables).
FOLLOW_UP_REFRESH_DELAY = 30.0
FOLLOW_UP_RETRY_DELAY = 300.0
FOLLOW_UP_ATTEMPTS = 6
# A zone whose device class changed loses its config entities; the new class's entities are
# added this long after, by a later scan, so they never meet the old ones being removed.
REBUILD_DELAY = 2.0
_FOLLOW_UP_KEY = f"{DOMAIN}_panel_config_follow_up"


@dataclass(frozen=True, slots=True)
class EntityDesc:
    """How one panel setting is shown in Home Assistant."""

    platform: str  # SELECT or SWITCH
    name: str
    slug: str  # unique_id suffix: lowercase letters and underscores only
    enabled_default: bool = False
    on_value: int = 1  # switches: raw value written for on
    off_value: int = 0  # switches: raw value written for off
    hidden: frozenset[int] = frozenset()  # selects: raw values never offered, shown as unknown


# Per zone settings, keyed by the settings map base key (settings_map.md 5.1).
# Location and the reed switch are enabled by default; everything else (chime and zone type
# included) is opt-in per device.
ZONE_ENTITIES: dict[str, EntityDesc] = {
    "EE_ZONE_CHIME": EntityDesc(SELECT, "Chime", "chime"),
    # 31 = "Not installed": shown as unknown, never offered
    "EE_ZONE_DESCRIPT": EntityDesc(SELECT, "Location", "zone_location", True, hidden=frozenset({31})),
    # 254 = "Wired Sensor", 255 = "N/A": set by the panel, never offered
    "EE_ZONE_TYPE": EntityDesc(SELECT, "Zone type", "zone_type", True, hidden=frozenset({254, 255})),
    "EE_SOAK_TEST_ZONE_ENABLE_TBL": EntityDesc(SWITCH, "Soak test", "soak_test"),
    # EE_DETECTOR_MOTION_DISARM_ACTIVITY ("Motion reporting while disarmed") is a 2-byte value:
    # no entity until its byte order is verified on the panel (REASON_BYTES).
    # the three alarm LED keys apply to disjoint device classes, so a zone only ever has one
    "EE_DETECTOR_MOTION_ALARM_LED": EntityDesc(SWITCH, "Alarm LED", "alarm_led"),
    "EE_DETECTOR_CONTACT_ALARM_LED": EntityDesc(SWITCH, "Alarm LED", "alarm_led"),
    "EE_DETECTOR_SHOCK_ALARM_LED": EntityDesc(SWITCH, "Alarm LED", "alarm_led"),
    "EE_DETECTOR_MOTION_EVENT_COUNTER": EntityDesc(SELECT, "Motion sensitivity", "motion_event_counter"),
    "EE_DETECTOR_MOTION_CAM_IMAGE_COLOUR": EntityDesc(SELECT, "Image colour", "cam_image_colour"),
    "EE_DETECTOR_MOTION_CAM_IMAGE_RESOLUTION": EntityDesc(SELECT, "Image resolution", "cam_image_resolution"),
    "EE_DET_MOTION_IMAGE_QUALITY": EntityDesc(SELECT, "Image quality", "cam_image_quality"),
    "EE_DETECTOR_MOTION_CAM_IMAGE_BRIGHTNESS": EntityDesc(SELECT, "Image brightness", "cam_image_brightness"),
    "EE_DETECTOR_MOTION_CAM_IMAGE_CONTRAST": EntityDesc(SELECT, "Image contrast", "cam_image_contrast"),
    "EE_DETECTOR_MOTION_CAM_MICROPFONE": EntityDesc(SWITCH, "Microphone", "cam_microphone"),
    "EE_DETECTOR_SHOCK_LOCAL_LOW_INTEGR": EntityDesc(SWITCH, "Accumulated shocks", "shock_accumulated"),
    # levels 1 to 19, each an option in the map: a select, not a number entity
    "EE_DETECTOR_SHOCK_SENSITIVITY": EntityDesc(SELECT, "Shock sensitivity", "shock_sensitivity"),
    # No session-less index: read in the bounded session pass of the manager (startup and
    # refresh button), written through the raw session path (not yet proven live).
    "EE_DETECTOR_SHOCK_REED_SW": EntityDesc(SWITCH, "Reed switch", "reed_switch", True),
    "EE_DET_CONT_REED_SWITCH_N1": EntityDesc(SWITCH, "Reed switch", "reed_switch", True),
    "EE_DETECTOR_SHOCK_EXT_INPUT": EntityDesc(SELECT, "Auxiliary input", "aux_input"),
    "EE_DETECTOR_CONTACT_INPUT_1": EntityDesc(SELECT, "Auxiliary input", "aux_input"),
    "EE_DET_TEMP_VERY_HOT": EntityDesc(SWITCH, "Very hot alert (35 C)", "temp_very_hot"),
    "EE_DET_TEMP_COLD": EntityDesc(SWITCH, "Cold alert (19 C)", "temp_cold"),
    "EE_DET_TEMP_FREEZING": EntityDesc(SWITCH, "Freezing alert (7 C)", "temp_freezing"),
    "EE_DET_TEMP_FREEZER": EntityDesc(SWITCH, "Freezer alert (-10 C)", "temp_freezer"),
}

# Zone settings that never become an entity (by pattern: the device record fields and
# partition bits; the explicit ones are in EXCLUDED).
ZONE_SKIP: frozenset[str] = frozenset()
_ZONE_DENY = re.compile(r"RFID|ENROL|SUBTYPE|PARTIT", re.IGNORECASE)
_SELECT_TYPES = frozenset({"BYTE", "BITS"})  # BYTES: see REASON_BYTES
_FREE_FORM_TYPES = frozenset({"STRING", "PHONE", "IP_STRING", "ACCOUNT", "TIME", "CODE", "CODE_HEX", "PIN"})
_RECORD = re.compile(r"_(RFID|ENROLLED|SUBTYPE)$")
_PARTITION = re.compile(r"PARTITON\+|PARTITION_LIST\+", re.IGNORECASE)  # membership bits (the map's spelling)

# Why a map entry gets no entity. Every shown, non-sensitive entry of the map is an entity or
# has one of these (test_coverage.py).
REASON_SENSITIVE = "sensitive: a code or another secret, never shown"
REASON_HIDDEN = "hidden setting (show is false in the map)"
REASON_DUPLICATE = "listed twice in the map: only the first entry is reachable by key"
REASON_FREE_FORM = "free-form: use visonic.panel_config_get/set"
REASON_RANGE = "a number range of more than 32 values: use visonic.panel_config_get/set"
REASON_RECORD = "device record field: it changes only by enrolling or removing the device"
REASON_PARTITION = "partition membership bit: set with visonic.panel_enrol_device or visonic.panel_config_set"
REASON_KIND = "a setting of a device kind with no entities: use visonic.panel_config_get/set"
REASON_BYTES = "a multi-byte value, byte order unverified: read it with visonic.panel_config_get"
# Excluded one by one (base key -> reason).
EXCLUDED: dict[str, str] = {
    "EE_PARTITIONIG_SET": "switching partitions on or off reorganises the whole panel: use visonic.panel_config_set",
    "EE_OPERATION_MODE": "the security standard decides which timer copies apply: use visonic.panel_config_set",
    # Not tried: the download sessions this integration opens may count as remote access.
    "EE_FLAGS9_DIALER_REMOTE_ACCESS": "turning remote access off may lock this integration out: "
    "use visonic.panel_config_set",
}
# coordinator.data.device entries (pyvisonic IndexName as device_type) -> settings map kind.
# pyvisonic numbers them from 1 by the panel's own slot (keypads at 0xB732, sirens at 0xB6E2,
# keyfobs at 0xB502, 10 bytes each, as in the map); a pendant is a panic button.
_DEVICE_KINDS = {"KEYPAD_TWO_WAY": "keypad", "SIREN": "siren", "KEYFOB": "keyfob", "PANIC_BUTTON": "pendant"}
DEVICE_KINDS = tuple(_DEVICE_KINDS.values())
# A copy of platform_manager.create_device_type (the device identifier prefix); a test checks
# it against that file.
_DEVICE_PREFIX = {
    "fob": "KF",
    "pad1": "KP",
    "pad2": "KT",
    "keypad": "KP",
    "wireless_commander": "KP",
    "repeater": "RP",
    "siren": "S",
}
_OFF_WORDS = frozenset({"off", "disable", "disabled", "not active", "no"})
_ON_WORDS = frozenset({"on", "enable", "enabled", "active", "yes"})

# Panel level settings, keyed by settings map key (settings_map.md 5.2). Volumes, voice prompts
# and squawk are enabled by default. Left out in v1: the "time" row (EE_AUTOARM_TIME_HOUR) and
# the read-only diagnostic rows (EE_OPERATION_MODE, EE_PARTITIONIG_SET).
# The entry delay, abort time and alarm cancel time keys are the EN-50131 ("OTHERS SETUP")
# copies; the DD243 and BS8243 copies are not bound in v1. This panel runs EN-50131
# (EE_OPERATION_MODE reads 2). The abort and cancel times are named with the standard because
# the other copies exist under the same label (the entry delays have no other copy).
PANEL_ENTITIES: dict[str, EntityDesc] = {
    "EE_ENTRY_DELAY1": EntityDesc(SELECT, "Entry delay 1", "entry_delay_one"),
    "EE_ENTRY_DELAY2": EntityDesc(SELECT, "Entry delay 2", "entry_delay_two"),
    "EE_EXIT_DELAY": EntityDesc(SELECT, "Exit delay", "exit_delay"),
    "EE_BELL_TIME": EntityDesc(SELECT, "Siren time", "siren_time"),
    "EE_ABORT_TIME": EntityDesc(SELECT, "Abort time (EN 50131)", "abort_time"),
    "EE_ALARM_CANCEL_TIME": EntityDesc(SELECT, "Alarm cancel time (EN 50131)", "alarm_cancel_time"),
    "EE_ZONE_SWING_COUNT": EntityDesc(SELECT, "Swinger stop", "swinger_stop"),
    "EE_KP_BEEPS_VOL_LEVEL": EntityDesc(SELECT, "Keypad beeps volume", "kp_beeps_volume", True),
    "EE_CHIME_SIGNAL_VOL_LEVEL": EntityDesc(SELECT, "Chime volume", "chime_volume", True),
    "EE_EXIT_ENTRY_BEEPS_VOL_LEVEL": EntityDesc(SELECT, "Exit/entry beeps volume", "exit_entry_beeps_volume", True),
    "EE_CONFIRM_BEEPS_VOL_LEVEL": EntityDesc(SELECT, "Confirmation beeps volume", "confirm_beeps_volume", True),
    "EE_TROUBLE_BEEPS_VOL_LEVEL": EntityDesc(SELECT, "Trouble beeps volume", "trouble_beeps_volume", True),
    "EE_VOICE_VOLUME_VOL_LEVEL": EntityDesc(SELECT, "Voice volume", "voice_volume", True),
    "EE_VOICE_OPTIONS": EntityDesc(SWITCH, "Voice prompts", "voice_prompts", True),
    "EE_SQUAWK_OPTION": EntityDesc(SWITCH, "Squawk", "squawk", True),
    "EE_SCREEN_SAVER": EntityDesc(SELECT, "Screen saver", "screen_saver"),
    "EE_NONE_ACTIVE_TIME": EntityDesc(SELECT, "Inactivity alert", "inactive_alert"),
    "EE_STROBE_TIMER": EntityDesc(SELECT, "Strobe time", "strobe_time"),
    "EE_FLAGS7_QUICK_ARM": EntityDesc(SWITCH, "Quick arm", "quick_arm"),
    "EE_FLAGS8_BYPASS_MODE": EntityDesc(SELECT, "Bypass mode", "bypass_mode"),
    "EE_FLAGS8_PIEZO_SIREN": EntityDesc(SWITCH, "Panel siren", "panel_siren"),
    "EE_PIAZZO_MODE_PART_1": EntityDesc(SELECT, "Exit/entry beeps", "piezo_beeps"),
    "EE_FLAGS4_AUTO_ARM_OPTION": EntityDesc(SWITCH, "Auto arm", "auto_arm"),
}


def panel_config_enabled(entry: Any) -> bool:
    """True when the entry's options turn panel configuration on (off by default)."""
    return bool((getattr(entry, "options", None) or {}).get(CONF_PANEL_CONFIG, False))


def _follow_option(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when panel configuration is switched on or off in the options.

    An options change does not reload this integration's entries. Turning panel configuration
    off must stop its entities (they stay in the registry, unavailable, with the user's
    choices), its refreshes and its TCP connections; turning it on must start them. Only this entry, only while loaded, only when the option itself changed.
    """
    initial = panel_config_enabled(entry)
    scheduled = {"done": False}

    @callback
    def _changed(change: Any, changed: Any) -> None:
        try:
            if (
                scheduled["done"]
                or change != ConfigEntryChange.UPDATED
                or getattr(changed, "entry_id", None) != entry.entry_id
                or getattr(changed, "state", None) is not ConfigEntryState.LOADED
                or panel_config_enabled(changed) == initial
            ):
                return
            scheduled["done"] = True
            _LOGGER.info("panel_config: turned %s in the options, reloading the entry", "off" if initial else "on")
            hass.config_entries.async_schedule_reload(entry.entry_id)
        except Exception:  # noqa: BLE001  never disturb the other config entry listeners
            _LOGGER.exception("panel_config: could not follow the option change")

    entry.async_on_unload(_safely(async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _changed)))


def _safely(func: Callable[[], Any]) -> Callable[[], None]:
    """Wrap a cleanup function so that it cannot raise.

    Home Assistant runs these while unloading the config entry or removing an entity. An
    exception there would leave the alarm integration in a failed unload.
    """

    @callback
    def _run() -> None:
        try:
            func()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("panel_config: cleanup failed", exc_info=True)

    return _run


def _squash(key: Any) -> str:
    """A map key without whitespace (some map keys have stray spaces)."""
    return "".join(str(key).split())


def zone_entity_desc(setting: Any) -> EntityDesc | None:
    """The description for a per zone setting, or None if it gets no entity."""
    base = _squash(setting.base)
    desc = ZONE_ENTITIES.get(base)
    if desc is not None:
        return desc
    if base in ZONE_SKIP or _ZONE_DENY.search(base) or setting.type == "BYTES":
        return None
    if setting.sensitive or not setting.options or setting.type not in _SELECT_TYPES:
        return None
    if getattr(setting, "show", True) is False:
        return None
    slug = slug_from_key(base)
    if not is_slug(slug):
        return None
    return EntityDesc(SELECT, clean_label(setting.label) or base, slug)


def panel_entity_desc(setting: Any) -> EntityDesc | None:
    """The curated description for a panel level setting, or None."""
    if setting.device is not None:
        return None
    return PANEL_ENTITIES.get(_squash(setting.key))


def _on_off(options: Mapping[Any, str]) -> tuple[int, int] | None:
    """``(on value, off value)`` for two options that plainly read on/off or enable/disable."""
    if len(options) != 2:
        return None
    found: dict[str, int] = {}
    for raw, label in options.items():
        word = " ".join(str(label).split()).casefold()
        side = "on" if word in _ON_WORDS else "off" if word in _OFF_WORDS else None
        if side is None or side in found:
            return None
        found[side] = int(raw)
    return found["on"], found["off"]


def _auto_desc(setting: Any, name: str) -> EntityDesc:
    """A disabled select, or a disabled switch for a plain off/on pair."""
    slug = slug_from_key(_squash(setting.base))
    pair = _on_off(setting.options)
    if pair is not None:
        return EntityDesc(SWITCH, name, slug, False, on_value=pair[0], off_value=pair[1])
    return EntityDesc(SELECT, name, slug)


_PANEL_NAMES: dict[int, tuple[Any, dict[Any, str]]] = {}


def _panel_names(smap: Any) -> dict[Any, str]:
    """Names for the uncurated panel level entities that do not repeat on the panel device.

    A label that repeats (the EN-50131, DD243 and BS8243 copies of the delays, the two screen
    saver settings) gets its menu section in front; if it still repeats, its key behind.
    """
    cached = _PANEL_NAMES.get(id(smap))
    if cached is not None and cached[0] is smap:
        return cached[1]
    settings = [s for s in smap if s.device is None]
    taken = {desc.name.casefold() for desc in PANEL_ENTITIES.values()}
    plain = [s for s in settings if _squash(s.key) not in PANEL_ENTITIES]
    counts: dict[str, int] = {}
    for s in plain:
        key = (clean_label(s.label) or s.key).casefold()
        counts[key] = counts.get(key, 0) + 1
    names: dict[Any, str] = {}
    for s in plain:
        name = clean_label(s.label) or _squash(s.key)
        if counts[name.casefold()] > 1 or name.casefold() in taken:
            section = clean_label(s.path[-1]) if s.path else ""
            name = f"{section} {name}".strip()
        names[s] = name
    seen: dict[str, int] = {}
    for name in names.values():
        seen[name.casefold()] = seen.get(name.casefold(), 0) + 1
    for s, name in names.items():
        if seen[name.casefold()] > 1 or name.casefold() in taken:
            names[s] = f"{name} ({_squash(s.key)})"
    _PANEL_NAMES[id(smap)] = (smap, names)
    return names


def classify(setting: Any, smap: Any) -> EntityDesc | str:
    """The entity description of one settings map entry, or the reason it gets no entity.

    The only place that decides: discovery uses it, and test_coverage.py walks the whole map
    with it. A description says nothing about whether the device is there; discovery checks.
    """
    base = _squash(setting.base)
    if setting.sensitive or smap.is_sensitive(setting.addr, setting.nbytes):
        return REASON_SENSITIVE
    if not setting.show:
        return REASON_HIDDEN
    if smap.get(setting.key) is not setting:
        return REASON_DUPLICATE
    if setting.type in _FREE_FORM_TYPES:
        return REASON_FREE_FORM
    if setting.type == "BYTES":
        return REASON_BYTES
    if base in EXCLUDED:
        return EXCLUDED[base]
    if _RECORD.search(base) or setting.type == "RFID":
        return REASON_RECORD
    if _PARTITION.search(base):
        return REASON_PARTITION
    if setting.type not in _SELECT_TYPES or not setting.options:
        # no list of options. None of these in the shipped map is a range of 32 values or less.
        if setting.min is not None and setting.max is not None:
            return REASON_RANGE
        return REASON_FREE_FORM
    kind = setting.kind
    if kind == "zone":
        return zone_entity_desc(setting) or REASON_FREE_FORM
    if kind is None:
        curated = panel_entity_desc(setting)
        if curated is not None:
            return curated
        return _auto_desc(setting, _panel_names(smap)[setting])
    if kind in DEVICE_KINDS:
        return _auto_desc(setting, clean_label(setting.label) or base)
    return REASON_KIND


def device_prefix(device_type: Any) -> str:
    """The device identifier prefix the integration gives a device (platform_manager.create_device_type)."""
    dt = str(device_type).lower()
    for needle, prefix in _DEVICE_PREFIX.items():
        if needle in dt:
            return prefix
    return "DU"


# ---------------------------------------------------------------------------- follow-up refresh


class _FollowUpRefresh:
    """One debounced ``manager.async_refresh`` per config entry for newly added entities.

    The manager reads a setting only once an entity has registered it, and entities are created
    after the manager's first refresh. Without this, every setting outside the zone type,
    location and chime tables would stay unknown until somebody pressed the refresh button.
    A refresh the manager refuses (panel armed or busy) is tried again a few times.
    """

    def __init__(self, hass: HomeAssistant, manager: Any) -> None:
        self._hass = hass
        self._manager = manager
        self._waiting: set[_PanelConfigEntity] = set()
        self._cancel: Callable[[], None] | None = None
        self._failures = 0
        self._closed = False

    @callback
    def request(self, entity: _PanelConfigEntity) -> None:
        """Ask for a refresh because this entity has no value yet. Restarts the timer."""
        if self._closed:
            return
        self._waiting.add(entity)
        self._failures = 0
        self._schedule(FOLLOW_UP_REFRESH_DELAY)

    @callback
    def cancel(self) -> None:
        """Drop everything (entry unload)."""
        self._closed = True
        self._waiting.clear()
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    @callback
    def _schedule(self, delay: float) -> None:
        if self._cancel is not None:
            self._cancel()
        self._cancel = async_call_later(self._hass, delay, self._async_fire)

    async def _async_fire(self, _now: Any) -> None:
        self._cancel = None
        waiting = {e for e in self._waiting if e.cfg_attached and e.cfg_raw is None}
        self._waiting = set(waiting)
        if not waiting or self._closed:
            return  # nothing left to read: something else already did
        try:
            await self._manager.async_refresh("enabled")
        except HomeAssistantError as err:  # the manager's text: no codes, safe to log
            self._failures += 1
            if self._closed:
                return
            if self._failures < FOLLOW_UP_ATTEMPTS:
                _LOGGER.debug("panel_config: follow-up refresh put off: %s", err)
                if self._cancel is None:
                    self._schedule(FOLLOW_UP_RETRY_DELAY)
                return
            _LOGGER.info(
                "panel_config: could not read %d setting(s) of new entities: %s. "
                "Press 'Refresh panel configuration' when the panel is disarmed",
                len(waiting),
                err,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("panel_config: follow-up refresh failed (%s)", type(err).__name__)
        # read, or given up: either way these entities are not asked for again
        self._waiting -= waiting
        self._failures = 0


@callback
def _follow_up(hass: HomeAssistant, entry: ConfigEntry, manager: Any) -> _FollowUpRefresh:
    """The follow-up refresh helper of a config entry (shared by the select and switch platforms)."""
    store: dict[str, _FollowUpRefresh] = hass.data.setdefault(_FOLLOW_UP_KEY, {})
    helper = store.get(entry.entry_id)
    if helper is None:
        helper = store[entry.entry_id] = _FollowUpRefresh(hass, manager)

        def _drop() -> None:
            store.pop(entry.entry_id, None)
            helper.cancel()

        entry.async_on_unload(_safely(_drop))
    return helper


# ---------------------------------------------------------------------------- entities


class _PanelConfigEntity(Entity):
    """Shared behaviour of the setting entities: identity, availability, listeners, writes."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        entry: ConfigEntry,
        manager: Any,
        setting: Any,
        desc: EntityDesc,
        identifier: str,
        unique_id: str,
        zone: int | None = None,
        rf_class: int | None = None,
        follow_up: _FollowUpRefresh | None = None,
        device_uid: str | None = None,
    ) -> None:
        self._coordinator = entry.runtime_data.coordinator
        self._device_uid = device_uid  # keypad, siren, keyfob, pendant: its key in coordinator.data.device
        self._manager = manager
        self._setting = setting  # the manager's own Setting object (settings compare by identity)
        self._desc = desc
        self._zone = zone  # 1-based zone number, None for a panel level setting
        self._rf_class = rf_class  # device class the setting was chosen for
        self._follow_up = follow_up
        self._same_device = True  # the zone still holds a device of that class
        self._was_connected: bool | None = None
        self._last_snapshot: tuple[bool, int | None] | None = None
        self.cfg_attached = False
        self._attr_name = desc.name
        self._attr_unique_id = unique_id
        self._attr_entity_registry_enabled_default = desc.enabled_default
        # identifiers only: attach to the existing device, never restate its name or model
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, identifier)})

    @property
    def cfg_raw(self) -> int | None:
        """The last verified raw value from the manager cache, None when unknown."""
        try:
            return self._manager.raw_value(self._setting)
        except Exception:  # noqa: BLE001
            return None

    def _connected(self) -> bool:
        """Panel connected and, for a zone or device setting, the device still known to the integration."""
        coordinator = self._coordinator
        if not coordinator.is_connected():
            return False
        data = coordinator.data
        if self._device_uid is not None:
            return data is not None and self._device_uid in (getattr(data, "device", None) or {})
        if self._zone is None:
            return True
        return data is not None and self._zone in data.zones

    def _check_device(self) -> bool:
        """For a zone setting: the device record still shows the class the setting belongs to."""
        if self._zone is None:
            return True
        try:
            record = self._manager.zone_record(self._zone)
        except Exception:  # noqa: BLE001
            return False
        return record is not None and record.get("rf_class") == self._rf_class

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Available when the panel is connected and the setting has been read."""
        return self._same_device and self._connected() and self.cfg_raw is not None

    async def async_added_to_hass(self) -> None:
        """Register the setting for refreshes and listen for cache and connection changes."""
        await super().async_added_to_hass()
        self.async_on_remove(_safely(self._manager.register_interest(self._setting)))
        self.async_on_remove(_safely(self._manager.async_add_listener(self._handle_manager_update)))
        self.async_on_remove(
            _safely(self._coordinator.async_add_listener(self._handle_coordinator_update))
        )
        self.cfg_attached = True
        raw = self.cfg_raw
        self._same_device = self._check_device()
        self._was_connected = self._connected()
        self._last_snapshot = (self._same_device, raw)
        if raw is None and self._follow_up is not None:
            self._follow_up.request(self)

    async def async_will_remove_from_hass(self) -> None:
        """Stop counting for the follow-up refresh."""
        self.cfg_attached = False
        await super().async_will_remove_from_hass()

    @callback
    def _handle_manager_update(self) -> None:
        """Manager cache changed: write the state if this setting's value or device did."""
        try:
            self._same_device = self._check_device()
            snapshot = (self._same_device, self.cfg_raw)
            if snapshot == self._last_snapshot:
                return
            self._last_snapshot = snapshot
            self.async_write_ha_state()
        except Exception:  # noqa: BLE001  never disturb the other listeners
            _LOGGER.debug("panel_config: state update failed for %s", self.entity_id, exc_info=True)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Integration data changed: write the state only if the availability did."""
        try:
            connected = self._connected()
            if connected == self._was_connected:
                return
            self._was_connected = connected
            self.async_write_ha_state()
        except Exception:  # noqa: BLE001  never disturb the coordinator's other listeners
            _LOGGER.debug("panel_config: state update failed for %s", self.entity_id, exc_info=True)

    async def _async_write(self, raw: int) -> None:
        """Write a raw value through the manager; the state follows the verified read-back."""
        try:
            await self._manager.async_set(self._setting, raw)
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001
            # only the error type: an unexpected error's text is not vetted for display
            raise HomeAssistantError(
                f"Panel configuration write failed ({type(err).__name__})"
            ) from err
        self._handle_manager_update()


class PanelConfigSelect(_PanelConfigEntity, SelectEntity):
    """A panel setting with a fixed list of options."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._to_raw: dict[str, int] = option_map(self._setting.options, self._desc.hidden)
        self._to_label: dict[int, str] = {raw: label for label, raw in self._to_raw.items()}
        self._option_labels: list[str] = list(self._to_raw)

    @property
    def options(self) -> list[str]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """The options the panel accepts for this setting."""
        return self._option_labels

    @property
    def current_option(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """The option for the cached raw value; None for a value that is not in the list."""
        raw = self.cfg_raw
        return None if raw is None else self._to_label.get(raw)

    async def async_select_option(self, option: str) -> None:
        """Write the option's raw value to the panel."""
        raw = self._to_raw.get(option)
        if raw is None:
            raise HomeAssistantError(f"'{option}' is not an option of {self._desc.name}")
        await self._async_write(raw)


class PanelConfigSwitch(_PanelConfigEntity, SwitchEntity):
    """A panel setting with exactly an on and an off value."""

    @property
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """On or off from the cached raw value; None for any other value."""
        raw = self.cfg_raw
        if raw == self._desc.on_value:
            return True
        if raw == self._desc.off_value:
            return False
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Write the on value to the panel."""
        await self._async_write(self._desc.on_value)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Write the off value to the panel."""
        await self._async_write(self._desc.off_value)


class PanelConfigRefreshButton(ButtonEntity):
    """Re-read the settings of every enabled config entity from the panel."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:database-refresh"
    _attr_name = "Refresh panel configuration"

    def __init__(self, entry: ConfigEntry, manager: Any, identifier: str, unique_id: str) -> None:
        self._coordinator = entry.runtime_data.coordinator
        self._manager = manager
        self._was_available: bool | None = None
        self._attr_unique_id = unique_id
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, identifier)})

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Available while the panel is connected."""
        return self._coordinator.is_connected()

    async def async_added_to_hass(self) -> None:
        """Follow the panel connection."""
        await super().async_added_to_hass()
        self.async_on_remove(_safely(self._coordinator.async_add_listener(self._handle_update)))
        self._was_available = self.available

    @callback
    def _handle_update(self) -> None:
        try:
            available = self.available
            if available == self._was_available:
                return
            self._was_available = available
            self.async_write_ha_state()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("panel_config: refresh button update failed", exc_info=True)

    async def async_press(self) -> None:
        """Read the enabled entities' settings again (a person asked: download sessions allowed)."""
        try:
            await self._manager.async_refresh("enabled", requested=True)
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Panel configuration refresh failed ({type(err).__name__})"
            ) from err


# ---------------------------------------------------------------------------- discovery


def _usable(setting: Any, desc: EntityDesc) -> bool:
    """Whether the map entry can back the described entity."""
    options = setting.options
    if setting.sensitive or not options or not is_slug(desc.slug):
        return False
    if desc.platform == SWITCH:
        return desc.on_value in options and desc.off_value in options
    return desc.platform == SELECT and bool(option_map(options, desc.hidden))


@callback
def _async_setup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    platform: str,
) -> None:
    """Start discovery for one platform. Entities appear later, as the manager learns the panel."""
    if entry.data.get(CONF_TYPE) != "ethernet":
        return  # serial and cloud entries have no panel configuration
    if platform == BUTTON:
        _follow_option(hass, entry)  # once per entry (the button platform is set up once)
    if not panel_config_enabled(entry):
        return  # opt-in: no manager, no entities, no refreshes, no extra TCP connections

    from .manager import async_get_manager  # noqa: PLC0415

    manager = async_get_manager(hass, entry)
    if not manager.supported:
        return

    vcd = entry.runtime_data
    coordinator = vcd.coordinator
    panel_id: int = vcd.panel_id
    panel_identifier = getAlarmPanelUniqueIdent(panel_id)
    device_registry = dr.async_get(hass)
    follow_up = _follow_up(hass, entry, manager)
    entity_class = PanelConfigSwitch if platform == SWITCH else PanelConfigSelect

    added: set[str] = set()  # unique_ids handed to async_add_entities
    objects: dict[str, Entity] = {}  # unique_id -> the entity object handed to async_add_entities
    zone_ids: dict[int, set[str]] = {}  # zone -> its unique_ids in `added`
    zone_seen: dict[int, tuple[Any, Any]] = {}  # zone -> (rf_class, state) already processed
    device_ids: dict[str, set[str]] = {}  # device_uid -> its unique_ids in `added`
    rebuilding: set[int] = set()  # zones whose entities were removed for a class change
    rebuild_timer: dict[str, Callable[[], None] | None] = {"cancel": None}
    # "records": the manager cache changed, so every zone's device record is looked at again
    flags = {"panel": False, "error": False, "records": True}

    def _remove_zone_entities(zone: int, keep: set[str]) -> None:
        """Drop a zone's config entities of this platform after a device class change.

        An entity whose unique_id the new class also has (``keep``) keeps its registry entry,
        so the user's enable, disable and rename choices stay: only the entity object goes,
        and the scan after REBUILD_DELAY adds a new one for the new class's setting under the
        same unique_id. The others leave the entity registry (Home Assistant then removes
        their objects).
        """
        registry = er.async_get(hass)
        for unique_id in sorted(zone_ids.pop(zone, set())):
            added.discard(unique_id)
            entity = objects.pop(unique_id, None)
            if unique_id in keep:
                if entity is not None and getattr(entity, "hass", None) is not None:
                    hass.async_create_task(entity.async_remove(), f"panel_config remove {unique_id}")
                continue
            entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
            if entity_id is not None:
                registry.async_remove(entity_id)

    def _zone_unique_ids(zone: int, identifier: str, smap: Any) -> set[str]:
        """The unique_ids of this platform the zone's current device class has."""
        out: set[str] = set()
        for setting in manager.zone_settings(zone):
            desc = classify(setting, smap)
            if isinstance(desc, EntityDesc) and desc.platform == platform and _usable(setting, desc):
                out.add(slugify(f"{identifier}_cfg_{desc.slug}"))
        return out

    async def _rebuild(_now: Any) -> None:
        rebuild_timer["cancel"] = None
        rebuilding.clear()
        flags["records"] = True
        _scan()

    def _cancel_rebuild() -> None:
        if rebuild_timer["cancel"] is not None:
            rebuild_timer["cancel"]()
            rebuild_timer["cancel"] = None

    entry.async_on_unload(_safely(_cancel_rebuild))

    def _device_exists(identifier: str) -> bool:
        # An entity with identifiers-only device info would otherwise create a nameless device.
        # Looked up the way the entity platform does: by identifier, within this config entry.
        ident = (DOMAIN, identifier)
        scoped = getattr(device_registry, "async_get_device_by_identifier", None)
        if scoped is not None:
            return scoped(ident, entry.entry_id) is not None
        return device_registry.async_get_device(identifiers={ident}) is not None

    def _make(
        setting: Any,
        desc: EntityDesc | str,
        identifier: str,
        zone: int | None,
        rf_class: int | None,
        *,
        device_uid: str | None = None,
    ) -> Entity | None:
        if not isinstance(desc, EntityDesc) or desc.platform != platform or not _usable(setting, desc):
            return None
        unique_id = slugify(f"{identifier}_cfg_{desc.slug}")
        if unique_id in added:
            return None
        entity = entity_class(
            entry,
            manager,
            setting,
            desc,
            identifier,
            unique_id,
            zone,
            rf_class,
            follow_up,
            device_uid=device_uid,
        )
        added.add(unique_id)
        objects[unique_id] = entity
        if zone is not None:
            zone_ids.setdefault(zone, set()).add(unique_id)
        if device_uid is not None:
            device_ids.setdefault(device_uid, set()).add(unique_id)
        return entity

    def _discover(new: list[Entity]) -> None:
        """Append the entities that can be created now. Progress is kept if this raises."""
        data = coordinator.data
        if data is None:
            return

        if platform == BUTTON:
            if not flags["panel"] and _device_exists(panel_identifier):
                unique_id = slugify(f"{panel_identifier}_cfg_refresh")
                new.append(PanelConfigRefreshButton(entry, manager, panel_identifier, unique_id))
                flags["panel"] = True
            return

        if not manager.ready:
            return

        smap = manager.map
        if not flags["panel"] and _device_exists(panel_identifier):
            for setting in manager.panel_settings():
                if entity := _make(setting, classify(setting, smap), panel_identifier, None, None):
                    new.append(entity)
            flags["panel"] = True

        zones = data.zones
        # A removed zone loses its device and entities in the integration; forget its ids so
        # that a later enrolment on the same zone number gets fresh entities.
        for zone in [z for z in zone_ids if z not in zones]:
            gone = zone_ids.pop(zone)
            added.difference_update(gone)
            for unique_id in gone:
                objects.pop(unique_id, None)
        for zone in [z for z in zone_seen if z not in zones]:
            del zone_seen[zone]

        recheck = flags["records"]
        for zone in list(zones):
            if zone in zone_seen and not recheck:
                continue  # done, and the device records have not changed since
            record = manager.zone_record(zone)
            if not record:
                continue  # device record not read yet
            rf_class = record.get("rf_class")
            seen = (rf_class, record.get("state"))
            if zone_seen.get(zone) == seen or zone in rebuilding:
                continue
            before = zone_seen.get(zone)
            identifier = create_sensor_unique_id(panel_id, zone)
            if before is not None and before[0] != rf_class and zone_ids.get(zone):
                # another device class: its settings differ, and the old entities would stay
                # unavailable for good. Remove them now, add the new class's ones a little later.
                _remove_zone_entities(zone, _zone_unique_ids(zone, identifier, smap))
                del zone_seen[zone]
                rebuilding.add(zone)
                if rebuild_timer["cancel"] is None:
                    rebuild_timer["cancel"] = async_call_later(hass, REBUILD_DELAY, _rebuild)
                continue
            if not _device_exists(identifier):
                continue  # try again on the next update
            for setting in manager.zone_settings(zone):
                if entity := _make(setting, classify(setting, smap), identifier, zone, rf_class):
                    new.append(entity)
            zone_seen[zone] = seen

        _discover_devices(new, data, smap)
        flags["records"] = False

    def _discover_devices(new: list[Entity], data: Any, smap: Any) -> None:
        """Keypads, sirens, keyfobs and pendants, each on the device the integration made for it."""
        devices = getattr(data, "device", None) or {}
        known: set[Any] = set()
        for uid, device in list(devices.items()):
            kind = _DEVICE_KINDS.get(str(getattr(device, "device_type", "")).upper())
            number = getattr(device, "id", None)
            if kind is None or not isinstance(number, int) or number not in smap.device_numbers(kind):
                continue
            known.add(uid)
            if uid in device_ids:
                continue
            identifier = create_device_unique_id(panel_id, device_prefix(device.device_type), number)
            if not _device_exists(identifier):
                continue
            device_ids.setdefault(uid, set())
            for setting in manager.device_settings(kind, number):
                if entity := _make(setting, classify(setting, smap), identifier, None, None, device_uid=uid):
                    new.append(entity)
        # A device that went away loses its HA device and entities in the integration; forget
        # its ids so that it gets fresh ones when it is back.
        for gone in [k for k in device_ids if k not in known]:
            ids = device_ids.pop(gone)
            added.difference_update(ids)
            for unique_id in ids:
                objects.pop(unique_id, None)

    @callback
    def _scan() -> None:
        """Coordinator and manager listener: add what became possible. Must never raise."""
        new: list[Entity] = []
        try:
            try:
                _discover(new)
            finally:
                if new:  # also after a partial failure: their unique_ids are already recorded
                    _LOGGER.debug("panel_config: adding %d %s entities", len(new), platform)
                    async_add_entities(new)
        except Exception:  # noqa: BLE001  a config entity must never disturb the alarm entities
            if not flags["error"]:
                flags["error"] = True
                _LOGGER.exception("panel_config: %s discovery failed (logged once)", platform)

    @callback
    def _scan_records() -> None:
        """Manager listener: the cache changed, so the device records may have too."""
        flags["records"] = True
        _scan()

    entry.async_on_unload(_safely(coordinator.async_add_listener(_scan)))
    entry.async_on_unload(_safely(manager.async_add_listener(_scan_records)))
    _scan()


@callback
def async_setup_selects(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Hook B: called at the end of select.py async_setup_entry, inside try/except."""
    _async_setup(hass, entry, async_add_entities, SELECT)


@callback
def async_setup_switches(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Hook C: called at the end of switch.py async_setup_entry, inside try/except."""
    _async_setup(hass, entry, async_add_entities, SWITCH)


@callback
def async_setup_buttons(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Hook D: called at the end of button.py async_setup_entry, inside try/except."""
    _async_setup(hass, entry, async_add_entities, BUTTON)
