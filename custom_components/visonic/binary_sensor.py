"""Binary Sensors for the connection to a Visonic PowerMax or PowerMaster Alarm System.

A Data Driven Binary Sensor Class for Visonic Sensors
"""
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
import logging
from types import MappingProxyType
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import (
    CONNECTION_STATUS_ATTRIBUTES,
    DOMAIN,
    MANUFACTURER,
    VISONIC_TRANSLATION_KEY,
)
from .coordinator_base import VisonicCoordinator
from .sensor_base_logic import VisonicBaseEntity
from .visonic_data_types import VisonicPanelData
from .visonic_entity_types import (
    STYPE_TO_HA_SENSOR_MAP,
    BinaryImageDownloadData,
    BinarySensorData,
    DeviceState,
    EntityDataType,
    PanelState,
    SensorState,
    StateField,
    VisonicBinarySensorKey,
    VisonicSensorDefinition,
    device_basic_attributes,
    empty_attributes,
    evaluate_binary_state_normal,
    evaluate_trouble,
    panel_trouble_attributes,
    sensor_full_attributes,
    sensor_subset_attributes,
)

_LOGGER = logging.getLogger(__name__)

@dataclass(frozen=True, kw_only=True)
class BinarySensorDefinition(VisonicSensorDefinition, BinarySensorEntityDescription):
    """Describe a Visonic binary sensor entity."""
BINARY_SENSOR_DEFINITIONS: Mapping[
    VisonicBinarySensorKey,
    BinarySensorDefinition,
] = MappingProxyType(
    {
        VisonicBinarySensorKey.ZONE_STATUS: BinarySensorDefinition(
            key="zone_status",
            device_class=None,  # When set to None then the class uses STYPE_TO_HA_SENSOR_MAP and the sensor type from ZoneSensorDetails
            source=EntityDataType.ZONE,  # use the "zones"
            data_key=StateField.STATUS,
            unique_extension="_status",
            translation_key=VISONIC_TRANSLATION_KEY,
            value_fn=evaluate_binary_state_normal,
            attributes_fn=sensor_full_attributes,
            friendly_name="Zone",
        ),
        VisonicBinarySensorKey.ZONE_CONTACT: BinarySensorDefinition(  # Much the same as previous but names have changed to live at the same time as Trigger
            key="zone_contact",
            device_class=BinarySensorDeviceClass.WINDOW,  # Default contact sensors to Window, user must change to door, garage door etc if needed
            source=EntityDataType.ZONE,  # use the "zones"
            data_key=StateField.STATUS,
            unique_extension="_contact",
            translation_key=VISONIC_TRANSLATION_KEY,
            value_fn=evaluate_binary_state_normal,
            attributes_fn=sensor_full_attributes,
            friendly_name="Contact",
        ),
        VisonicBinarySensorKey.ZONE_BATTERY: BinarySensorDefinition(
            key="zone_battery",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.BATTERY,
            source=EntityDataType.ZONE,  # use the "zones"
            data_key=StateField.LOW_BATTERY,
            unique_extension="_battery",
            translation_key=VISONIC_TRANSLATION_KEY,
            value_fn=evaluate_binary_state_normal,
            attributes_fn=partial(sensor_subset_attributes, lst=[]),
            friendly_name="Battery",
        ),
        VisonicBinarySensorKey.DEVICE_BATTERY: BinarySensorDefinition(
            key="device_battery",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.BATTERY,
            source=EntityDataType.DEVICE,  # use the "device"
            data_key=StateField.LOW_BATTERY,
            unique_extension="_battery",
            translation_key=VISONIC_TRANSLATION_KEY,
            value_fn=evaluate_binary_state_normal,
            attributes_fn=device_basic_attributes,
            friendly_name="Battery",
        ),
        VisonicBinarySensorKey.DEVICE_TAMPER: BinarySensorDefinition(
            key="device_tamper",
            device_class=BinarySensorDeviceClass.TAMPER,
            source=EntityDataType.DEVICE,
            data_key=StateField.TAMPER,
            unique_extension="_tamper",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_tamper",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=device_basic_attributes,
            friendly_name="Tamper",
        ),
        VisonicBinarySensorKey.DEVICE_PROBLEM: BinarySensorDefinition(
            key="device_problem",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.DEVICE,
            data_key=StateField.TROUBLE,
            unique_extension="_problem",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_trouble",
            value_fn=evaluate_trouble,
            attributes_fn=device_basic_attributes,
            friendly_name="Trouble",
        ),
        VisonicBinarySensorKey.PANEL_BATTERY: BinarySensorDefinition(
            key="panel_battery",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.BATTERY,
            source=EntityDataType.PANEL,  # use the panelstate
            data_key=StateField.BATTERY_LEVEL,  # use this key to get the value from the panelstate
            unique_extension="_battery",
            translation_key=VISONIC_TRANSLATION_KEY,
            value_fn=evaluate_binary_state_normal,
            attributes_fn=empty_attributes,
            friendly_name="Battery",
        ),
        VisonicBinarySensorKey.ZONE_TAMPER: BinarySensorDefinition(
            key="zone_tamper",
            device_class=BinarySensorDeviceClass.TAMPER,
            source=EntityDataType.ZONE,
            data_key=StateField.ZONETAMPER,
            unique_extension="_tamper",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_tamper",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=partial(sensor_subset_attributes, lst=[]),
            friendly_name="Tamper",
        ),
        VisonicBinarySensorKey.PANEL_TAMPER: BinarySensorDefinition(
            key="panel_tamper",
            device_class=BinarySensorDeviceClass.TAMPER,
            source=EntityDataType.PANEL,
            data_key=StateField.TAMPER,
            unique_extension="_tamper",
            translation_key=VISONIC_TRANSLATION_KEY + "_panel_tamper",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=empty_attributes,
            friendly_name="Tamper",
        ),
        VisonicBinarySensorKey.ZONE_PROBLEM: BinarySensorDefinition(
            key="zone_problem",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.ZONE,
            data_key=StateField.PROBLEM,
            unique_extension="_problem",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_trouble",
            value_fn=lambda value: evaluate_trouble(value),
            attributes_fn=partial(sensor_subset_attributes, lst=["zone_trouble"]),
            friendly_name="Trouble",
        ),
        VisonicBinarySensorKey.ZONE_MISSING: BinarySensorDefinition(
            key="zone_missing",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.ZONE,
            data_key=StateField.ISMISSING,
            unique_extension="_missing",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_missing",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=partial(sensor_subset_attributes, lst=[]),  # "zone_missing"
            friendly_name="Missing",
        ),
        VisonicBinarySensorKey.ZONE_ONEWAY: BinarySensorDefinition(
            key="zone_oneway",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.ZONE,
            data_key=StateField.ISONEWAY,
            unique_extension="_oneway",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_oneway",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=partial(sensor_subset_attributes, lst=[]),  # "zone_oneway"
            friendly_name="One-Way",
        ),
        VisonicBinarySensorKey.ZONE_INACTIVE: BinarySensorDefinition(
            key="zone_inactive",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.ZONE,
            data_key=StateField.ISINACTIVE,
            unique_extension="_inactive",
            translation_key=VISONIC_TRANSLATION_KEY + "_zone_inactive",
            value_fn=evaluate_binary_state_normal,
            attributes_fn=partial(sensor_subset_attributes, lst=[]),  # "zone_inactive"
            friendly_name="Inactive",
        ),
        VisonicBinarySensorKey.PANEL_PROBLEM: BinarySensorDefinition(
            key="panel_problem",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=BinarySensorDeviceClass.PROBLEM,
            source=EntityDataType.PANEL,
            data_key=StateField.TROUBLE,
            unique_extension="_problem",
            translation_key=VISONIC_TRANSLATION_KEY + "_panel_trouble",
            value_fn=lambda value: evaluate_trouble(value),
            attributes_fn=panel_trouble_attributes,
            friendly_name="Trouble",
        ),
    }
)
SensorData = BinaryImageDownloadData | BinarySensorData

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Visonic Alarm Binary Sensors."""
    #_LOGGER.debug("[async_setup_entry] start")

    @callback
    def async_add_binary_sensor(sensor_data: SensorData | list[SensorData]) -> None:
        """Add Visonic Binary Sensor."""

        if isinstance(sensor_data, SensorData):
            sensor_data = [sensor_data] # make it a list of 1

        entities: list[VisonicBinaryEntity | VisonicImageDownloadBinarySensor] = []

        for sensor in sensor_data:
            if isinstance(sensor, BinarySensorData):
                vbs = VisonicBinaryEntity(
                    entry,
                    sensor.device_id,
                    sensor.identifier,
                    sensor.initial_state,
                    sensor.sensor_definition,
                )
                entities.append(vbs)
            elif isinstance(sensor, BinaryImageDownloadData):
                vbs = VisonicImageDownloadBinarySensor(entry, sensor.identifier)
                entities.append(vbs)

        if len(entities) > 0:
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_add_{Platform.BINARY_SENSOR}",
            async_add_binary_sensor,
        )
    )

    @callback
    def async_add_cloud_connection_sensors(identifier: str) -> None:
        """Add the cloud API and panel reporting diagnostics."""
        async_add_entities(
            [
                VisonicCloudConnectionBinarySensor(entry, identifier, "power_manage"),
                VisonicCloudConnectionBinarySensor(entry, identifier, "panel"),
            ]
        )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_add_cloud_connection",
            async_add_cloud_connection_sensors,
        )
    )

    @callback
    def async_add_cloud_uplink_sensor(uplink: Any) -> None:
        """Add the PowerLink 3.1 cloud uplink diagnostic entity."""
        async_add_entities([VisonicCloudUplinkBinarySensor(uplink)])

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_add_cloud_uplink",
            async_add_cloud_uplink_sensor,
        )
    )

    @callback
    def async_add_connection_sensor(identifier: str) -> None:
        """Add the direct panel connection diagnostic entity."""
        async_add_entities([VisonicConnectionBinarySensor(entry, identifier)])

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{DOMAIN}_{entry.entry_id}_add_connection",
            async_add_connection_sensor,
        )
    )


class VisonicImageDownloadBinarySensor(CoordinatorEntity[VisonicCoordinator], BinarySensorEntity):
    """Panel-level indicator: on while the panel is downloading a PIR camera image sequence.

    Reflects platform_manager.image_download_active(); resets to off on (re)connect (the coordinator
    clears the download state then). While on, image request presses are queued rather than sent.
    """

    _attr_has_entity_name = True
    _attr_name = "Image Download Active"

    def __init__(self, entry: ConfigEntry, identifier: str) -> None:
        """Initialize the panel image-download indicator."""
        vcd: VisonicPanelData = entry.runtime_data
        super().__init__(coordinator=vcd.coordinator)
        self._attr_available = True
        self._attr_translation_key = VISONIC_TRANSLATION_KEY + "_image_download_active"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer=MANUFACTURER,
        )
        self._attr_unique_id = slugify(f"{identifier}_image_download_active")

    @property
    def is_on(self) -> bool:
        """Return True while a panel image download/retransmit is in progress."""
        #self._attr_available = self.coordinator.is_power_master()
        return self.coordinator.image_download_active()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Which camera the panel is sending, and how many requests are waiting behind it."""
        #self._attr_available = self.coordinator.is_power_master()
        return self.coordinator.image_download_data()


class VisonicCloudConnectionBinarySensor(
    CoordinatorEntity[VisonicCoordinator], BinarySensorEntity
):
    """Report cloud API access or the panel's reported cloud connection."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, entry: ConfigEntry, identifier: str, connection: str
    ) -> None:
        """Initialize a cloud connection diagnostic sensor."""
        vcd: VisonicPanelData = entry.runtime_data
        super().__init__(coordinator=vcd.coordinator)
        self._connection = connection
        self._attr_name = (
            "PowerManage connection" if connection == "power_manage" else "Panel reporting"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer=MANUFACTURER,
        )
        self._attr_unique_id = slugify(f"{identifier}_{connection}_connection")

    @property
    def available(self) -> bool:
        """Stay available so a failed cloud request is shown as off, not unavailable."""
        return getattr(self.coordinator, "cloud_alarm", None) is not None

    @property
    def is_on(self) -> bool | None:
        """Return the independent cloud API or panel connection status."""
        if self._connection == "power_manage":
            return self.coordinator.cloud_api_connected
        return self.coordinator.panel_cloud_connected


class VisonicCloudUplinkBinarySensor(BinarySensorEntity):
    """On while the PowerLink 3.1 cloud uplink has its cloud link up."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "cloud_uplink_connected"
    _attr_should_poll = False

    def __init__(self, uplink: Any) -> None:
        """Initialize from a cloud_uplink.VisonicCloudUplink."""
        self._uplink = uplink
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uplink.identifier)},
            manufacturer=MANUFACTURER,
        )
        self._attr_unique_id = uplink.unique_ids["binary_sensor"]

    async def async_added_to_hass(self) -> None:
        """Follow the uplink's state changes."""
        self.async_on_remove(self._uplink.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Available while the uplink is running."""
        return self._uplink.running

    @property
    def is_on(self) -> bool:
        """Return whether the cloud link is up."""
        return self._uplink.connected


class VisonicConnectionBinarySensor(
    CoordinatorEntity[VisonicCoordinator], BinarySensorEntity
):
    """Expose direct panel connectivity and reconnect diagnostics."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connection"

    def __init__(self, entry: ConfigEntry, identifier: str) -> None:
        """Initialize the panel connection diagnostic entity."""
        vcd: VisonicPanelData = entry.runtime_data
        super().__init__(coordinator=vcd.coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer=MANUFACTURER,
        )
        self._attr_unique_id = slugify(f"{identifier}_connection")

    @property
    def available(self) -> bool:
        """Remain available to report a disconnected panel and its diagnostics."""
        return True

    @property
    def is_on(self) -> bool:
        """Return whether panel communication is confirmed."""
        return self.coordinator.get_panel_and_partition_state(None).connected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return connection retry and disconnection diagnostics."""
        if self.coordinator.data is None:
            return {}
        status = self.coordinator.data.statusdict
        return {
            key: status[key]
            for key in CONNECTION_STATUS_ATTRIBUTES
            if key in status
        }


class VisonicBinaryEntity(VisonicBaseEntity, BinarySensorEntity):
    """Binary sensor that reports the latest value received from the panel."""

    entity_description: BinarySensorDefinition

    def __init__(
        self,
        entry: ConfigEntry,
        sensor_id: int | str,
        identifier: str,
        initial_state: bool | None,
        definition: VisonicBinarySensorKey,
    ) -> None:
        """Initialize the binary sensor."""
        self.entity_description = BINARY_SENSOR_DEFINITIONS[definition]
        if self.entity_description.translation_key is None:
            self._attr_translation_key = VISONIC_TRANSLATION_KEY
        super().__init__(
            entry, sensor_id, identifier, initial_state, self.entity_description
        )
        self._attr_available = False
    def update_local(
        self, state: SensorState | DeviceState | PanelState | None

    ) -> None:
        """Update the entity from the latest panel state."""
        if state is None:

            self.current_value = None
            return
        if self.entity_description.device_class is None and isinstance(
            state, SensorState
        ):

            self._attr_device_class = STYPE_TO_HA_SENSOR_MAP[state.sensor_type.type]
        data_raw = getattr(state, self.definition.data_key.value, None)


        self.current_value = self.definition.value_fn(data_raw)


    @property
    def is_on(self) -> bool | None:
        """Return the latest reported binary state."""
        return self.current_value
