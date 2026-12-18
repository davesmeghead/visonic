"""Event entities for Visonic alarm zones, and the panel activity event entity."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, override

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TYPE, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import slugify

from .const import (
    DOMAIN,
    MANUFACTURER,
    PE_EVENT,
    PE_EVENT_CODE,
    PE_NAME,
    PE_PARTITION,
    PE_SOURCE_CODE,
    PE_SOURCE_NUMBER,
    PE_SOURCE_TYPE,
    PE_TIME,
    SIGNAL_PANEL_ACTIVITY,
)
from .direct.language_decoder import LanguageDecoder
from .sensor_base_logic import VisonicBaseEntity
from .utils import getAlarmPanelUniqueIdent
from .visonic_entity_types import (
    DeviceState,
    EntityDataType,
    EventData,
    PanelState,
    SensorState,
    StateField,
    VisonicEventKey,
    VisonicSensorDefinition,
    sensor_full_attributes,
)
from .visonic_types import AlarmSensorType, DeviceType


@dataclass(frozen=True, kw_only=True)
class EventDefinition(VisonicSensorDefinition, EventEntityDescription):
    """Describe a zone event entity."""

    event_type: str


EVENT_DEFINITIONS: Mapping[VisonicEventKey, EventDefinition] = MappingProxyType(
    {
        VisonicEventKey.ZONE_TRIGGER: EventDefinition(
            key="zone_trigger",
            translation_key="zone_trigger",
            source=EntityDataType.ZONE,
            data_key=StateField.TRIGGERED,
            unique_extension="_trigger",
            friendly_name="Trigger",
            value_fn=lambda value: value,
            attributes_fn=sensor_full_attributes,
            event_type="triggered",
            event_types=["triggered"],
        ),
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up zone event entities for a config entry."""

    @callback
    def async_add_events(events: EventData | list[EventData]) -> None:
        if entry.data.get(CONF_TYPE) == DeviceType.CLOUD:
            return
        event_list = events if isinstance(events, list) else [events]
        async_add_entities(VisonicEventEntity(entry, event) for event in event_list)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_add_{Platform.EVENT}",
            async_add_events,
        )
    )

    if entry.data.get(CONF_TYPE) != DeviceType.CLOUD:
        # The panel device must exist, with its name, before its first entity is added; otherwise
        # a fresh install names the entity event.panel_activity instead of event.<panel>_panel_activity.
        entry.runtime_data.coordinator.platform_manager.set_alarm_device_information()
        async_add_entities([VisonicPanelActivityEntity(entry)])


class VisonicEventEntity(VisonicBaseEntity, EventEntity):
    """Emit an event whenever the direct panel's trigger counter changes."""

    entity_description: EventDefinition

    def __init__(self, entry: ConfigEntry, event: EventData) -> None:
        """Initialize a zone event entity."""
        self.entity_description = EVENT_DEFINITIONS[event.event_definition]
        if event.sensor_type in (AlarmSensorType.MOTION, AlarmSensorType.CAMERA):
            self._attr_device_class = EventDeviceClass.MOTION
        self._last_trigger: int | None = None
        super().__init__(
            entry,
            event.device_id,
            event.identifier,
            None,
            self.entity_description,
        )

    @override
    def update_local(
        self, state: SensorState | DeviceState | PanelState | None
    ) -> None:
        """Emit an event for each observed trigger counter change."""
        if not isinstance(state, SensorState):
            self._last_trigger = None
            return
        trigger_count = state.triggered
        if trigger_count is None:
            self._last_trigger = None
            return
        if self._last_trigger is not None and trigger_count != self._last_trigger:
            self._trigger_event(self.entity_description.event_type)
        self._last_trigger = trigger_count

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Rebaseline after an unavailable coordinator update."""
        if (
            not self.coordinator.last_update_success
            or not self.coordinator.is_connected()
        ):
            self._last_trigger = None
            self._attr_available = False
            self.async_write_ha_state()
            return
        if self._update():
            self.async_write_ha_state()


# One event type per panel event, from the English event names so that the types do not change
# with the language setting. The localised text is in the "event" attribute.
_EVENT_TYPE_BY_CODE: list[str] = [slugify(name) or "unknown" for name in LanguageDecoder.log_event]
PANEL_ACTIVITY_EVENT_TYPES: list[str] = sorted({*_EVENT_TYPE_BY_CODE, "unknown"})


def panel_activity_event_type(code: Any) -> str:
    """Event type for a panel event code."""
    if isinstance(code, int) and 0 <= code < len(_EVENT_TYPE_BY_CODE):
        return _EVENT_TYPE_BY_CODE[code]
    return "unknown"


def panel_activity_attributes(data: Mapping[str, Any]) -> dict[str, Any]:
    """Attributes recorded with one panel event."""
    when = data.get(PE_TIME)
    attributes: dict[str, Any] = {
        "event": data.get(PE_EVENT),
        "event_code": data.get(PE_EVENT_CODE),
        "source": data.get(PE_NAME),
        "source_type": data.get(PE_SOURCE_TYPE),
        "source_number": data.get(PE_SOURCE_NUMBER),
        "source_code": data.get(PE_SOURCE_CODE),
        "partition": data.get(PE_PARTITION),
        "panel_time": when.isoformat() if isinstance(when, datetime) else when,
    }
    return {key: value for key, value in attributes.items() if value is not None}


class VisonicPanelActivityEntity(EventEntity):
    """Record every panel event (arm, disarm, alarm, trouble...) with what caused it.

    For example arm away by Fob 03 gives event type "armed_away" with source_type "fob" and
    source_number 3. The same events are still fired on the bus as visonic_alarm_panel_state.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "panel_activity"
    _attr_should_poll = False
    _attr_event_types = PANEL_ACTIVITY_EVENT_TYPES

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialise on the alarm panel device."""
        self._entry = entry
        identifier = getAlarmPanelUniqueIdent(entry.runtime_data.panel_id)
        self._attr_unique_id = slugify(f"{identifier}_panel_activity")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer=MANUFACTURER,
        )

    async def async_added_to_hass(self) -> None:
        """Listen for panel events."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_PANEL_ACTIVITY.format(self._entry.entry_id),
                self._handle_panel_event,
            )
        )

    @callback
    def _handle_panel_event(self, data: Mapping[str, Any]) -> None:
        """Record one panel event."""
        self._trigger_event(
            panel_activity_event_type(data.get(PE_EVENT_CODE)),
            panel_activity_attributes(data),
        )
        self.async_write_ha_state()
