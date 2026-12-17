"""Visonic Sensor integration for PowerMax/PowerMaster alarm system.

This module exposes 2 sensors:
VisonicAlarmSensor: a read-only sensor entity that reports alarm status only.
        It does NOT support arming, disarming, or other interactions with the panel.
VisonicFloatEntity: A generic floating point entity.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.components.sensor.const import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import LIGHT_LUX, EntityCategory, Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .alarm_base_logic import AlarmBaseLogic
from .const import DOMAIN, MANUFACTURER, VISONIC_TRANSLATION_KEY
from .sensor_base_logic import VisonicBaseEntity
from .visonic_data_types import VisonicPanelData
from .visonic_entity_types import (
    AlarmPanelData,
    EntityDataType,
    FloatSensorData,
    StateField,
    VisonicFloatSensorKey,
    VisonicSensorDefinition,
    evaluate_float_normal,
    sensor_subset_attributes,
)


@dataclass(frozen=True, kw_only=True)
class FloatSensorDefinition(VisonicSensorDefinition, SensorEntityDescription):
    """Describe a Visonic numeric sensor entity."""
FLOAT_SENSOR_DEFINITIONS: Mapping[VisonicFloatSensorKey, FloatSensorDefinition] = (
    MappingProxyType(
        {
            VisonicFloatSensorKey.ZONE_TEMP: FloatSensorDefinition(
                key="zone_temp",
                device_class=SensorDeviceClass.TEMPERATURE,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=UnitOfTemperature.CELSIUS,
                suggested_display_precision=1,
                source=EntityDataType.ZONE,
                data_key=StateField.TEMPERATURE,
                unique_extension="_temp",
                translation_key=VISONIC_TRANSLATION_KEY,
                value_fn=evaluate_float_normal,
                attributes_fn=partial(sensor_subset_attributes, lst=[]),
                friendly_name="Temperature",
            ),
            VisonicFloatSensorKey.ZONE_LUX: FloatSensorDefinition(
                key="zone_luminance",
                device_class=SensorDeviceClass.ILLUMINANCE,
                state_class=SensorStateClass.MEASUREMENT,
                native_unit_of_measurement=LIGHT_LUX,
                suggested_display_precision=1,
                source=EntityDataType.ZONE,
                data_key=StateField.LUMINANCE,
                unique_extension="_luminance",
                translation_key=VISONIC_TRANSLATION_KEY,
                value_fn=evaluate_float_normal,
                attributes_fn=partial(sensor_subset_attributes, lst=[]),
                friendly_name="Luminance",
            ),
        }
    )
)

SensorData = AlarmPanelData | FloatSensorData

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Visonic sensor entities for a config entry."""

    @callback
    def async_add_sensor(
        data: SensorData | list[SensorData],
    ) -> None:
        """Create and add Visonic sensor entities (read-only)."""
        entities: list[VisonicAlarmSensor | VisonicFloatEntity] = []
        data_list = data if isinstance(data, list) else [data]

        vcd: VisonicPanelData = entry.runtime_data
        if vcd:
            for item in data_list:
                match item:
                    case FloatSensorData():
                        vbs = VisonicFloatEntity(entry, item.device_id, item.identifier, item.initial_state, item.sensor_definition)
                        entities.append(vbs)
                    case AlarmPanelData():
                        entities.extend(
                            e
                            for e in vcd.coordinator.alarm_and_sensor_common_setup(
                                entry=entry,
                                alarm=False,
                                ref=0,
                                piu=item.partitions,
                                identifier=item.identifier,
                                show_keypad=False,
                            )
                            if isinstance(e, VisonicAlarmSensor)
                        )
            if len(entities) > 0:
                async_add_entities(entities, True)

    # Register dispatcher so new partitions can be added dynamically
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{DOMAIN}_{entry.entry_id}_add_{Platform.SENSOR}", async_add_sensor
        )
    )

    @callback
    def async_add_cloud_uplink_sensor(uplink: Any) -> None:
        """Add the PowerLink 3.1 cloud uplink state entity."""
        async_add_entities([VisonicCloudUplinkSensor(uplink)])

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{DOMAIN}_{entry.entry_id}_add_cloud_uplink", async_add_cloud_uplink_sensor
        )
    )


class VisonicCloudUplinkSensor(SensorEntity):
    """State of the PowerLink 3.1 cloud uplink: connected, paused, backing off or disconnected."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["connected", "paused", "backing_off", "disconnected"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "cloud_uplink_state"
    _attr_should_poll = False

    def __init__(self, uplink: Any) -> None:
        """Initialize from a cloud_uplink.VisonicCloudUplink."""
        self._uplink = uplink
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uplink.identifier)},
            manufacturer=MANUFACTURER,
        )
        self._attr_unique_id = uplink.unique_ids["sensor"]

    async def async_added_to_hass(self) -> None:
        """Follow the uplink's state changes."""
        self.async_on_remove(self._uplink.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Available while the uplink is running."""
        return self._uplink.running

    @property
    def native_value(self) -> str:
        """Return the uplink state."""
        return self._uplink.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Last message id and last cloud request time (no host, key or panel data)."""
        return self._uplink.attributes


class VisonicAlarmSensor(AlarmBaseLogic, SensorEntity):
    """A Sensor that mimics an Alarm Panel for Minimal operation."""
    def __init__(self, entry: ConfigEntry, partition: int | None, identifier: str):
        """Initialise and pass on the mro."""
        super().__init__(
            entry=entry,
            partition=partition,
            identifier=identifier,
            show_keypad=False,
        )

    # Implement the abstract class
    def update_local(self, entry: ConfigEntry) -> None:
        """Update the sensor's state from coordinator data."""
        self._attr_available = self.panel_state_data.connected
        self._attr_native_value = self.panel_state_data.alarm_state
        if self.panel_state_data.connected:
            self._attr_extra_state_attributes = self.panel_state_data.attributes
            self._attr_changed_by = self.panel_state_data.last_event_name


class VisonicFloatEntity(VisonicBaseEntity, SensorEntity):
    """Float sensor entity."""

    entity_description: FloatSensorDefinition

    def __init__(
        self,
        entry: ConfigEntry,
        sensor_id: int,
        identifier: str,
        initial_state: float | None,
        definition: VisonicFloatSensorKey,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = FLOAT_SENSOR_DEFINITIONS[definition]
        if self.entity_description.translation_key is None:
            self._attr_translation_key = VISONIC_TRANSLATION_KEY
        super().__init__(
            entry, sensor_id, identifier, initial_state, self.entity_description
        )

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        return self.current_value
