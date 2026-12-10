"""Event entities for Visonic alarm zones."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import override

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TYPE, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .sensor_base_logic import VisonicBaseEntity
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
