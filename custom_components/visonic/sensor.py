"""Visonic Sensor integration for PowerMax/PowerMaster alarm system.

This module exposes generic floating point sensor entities.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.components.sensor.const import SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import LIGHT_LUX, Platform, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, VISONIC_TRANSLATION_KEY
from .sensor_base_logic import VisonicBaseEntity
from .visonic_data_types import VisonicPanelData
from .visonic_entity_types import (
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

SensorData = FloatSensorData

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
        entities: list[VisonicFloatEntity] = []
        data_list = data if isinstance(data, list) else [data]

        vcd: VisonicPanelData = entry.runtime_data
        if vcd:
            for item in data_list:
                match item:
                    case FloatSensorData():
                        vbs = VisonicFloatEntity(entry, item.device_id, item.identifier, item.initial_state, item.sensor_definition)
                        entities.append(vbs)
            if len(entities) > 0:
                async_add_entities(entities, True)

    # Register dispatcher so new partitions can be added dynamically
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{DOMAIN}_{entry.entry_id}_add_{Platform.SENSOR}", async_add_sensor
        )
    )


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
