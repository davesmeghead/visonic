"""Helper classes for the coordinator."""

import asyncio
import re
from typing import Any

from typing_extensions import Sentinel

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TYPE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send

try:
    from homeassistant.helpers.typing import Undefined
except ImportError:
    from homeassistant.helpers.typing import UNDEFINED as Undefined

from .const import (
    CONF_EMULATION_MODE,
    CONF_ENABLE_SENSOR_BYPASS,
    CONF_EXCLUDE_SENSOR,
    CONF_EXCLUDE_SWITCH,
    DOMAIN,
    MANUFACTURER,
    PARTITION_ID_WHEN_BASE,
)
from .image_manager import ImageManager
from .log_events import logEvents
from .panel_event_logger import PanelEventLogger
from .utils import (
    create_device_label,
    create_device_unique_id,
    create_sensor_label,
    create_sensor_unique_id,
    create_siren_unique_id,
    create_switch_label,
    create_switch_unique_id,
    getAlarmPanelUniqueIdent,
    parse_int_list,
    to_bool,
)
from .visonic_entity_types import (
    AlarmPanelData,
    AlarmSensorType,
    BinaryImageDownloadData,
    BinarySensorData,
    DeviceState,
    EventData,
    FloatSensorData,
    SensorState,
    SwitchState,
    VisonicBinarySensorKey,
    VisonicEventKey,
    VisonicFloatSensorKey,
    ZoneSensorData,
)
from .visonic_types import DeviceType, EmulationMode


class PlatformManager:
    """Generic Platform Manager."""

    def __init__(
        self,
        hass: HomeAssistant,
        panelident: int,
        entry: ConfigEntry,
        logger: logEvents,
        image_manager: ImageManager,
    ) -> None:
        """Initialize the Event Logger."""
        self.hass = hass
        self.entry = entry
        self.logger = logger
        self.panel_ident = panelident
        self.image_manager = image_manager
        self._alarm_device_id: str | None = None

        self.rationalised_ha_devices = False

        self.visonic_alarm_setup_lock = asyncio.Lock()

        self._createdAlarmPanel = False
        self._created_cloud_connection_sensors = False
        self._created_connection_sensor = False
        self.created_download_active_sensor = False
        self.panel_entity_name: dict[int, str] = {}

        # Use a Generic to manage the lists of sensors and switches.
        #    The functions in this class do not need to know the internals,
        #       we just add/remove them from the dictionaries
        # Dictionary of sensors that are current and valid
        self._sensor_dict: dict[int, SensorState] = {}
        # Dictionary of switches that are current and valid
        self._switch_dict: dict[int, SwitchState] = {}
        # Dictionary of devices that are current and valid, e.g. fobs, sirens etc.
        self._device_dict: dict[str, DeviceState] = {}

        # Dictionary of sensors that have been created (and do not need creating again)
        self._sensor_created_set : set[int] = set()
        # Dictionary of switches that have been created (and do not need creating again)
        self._switch_created_set : set[int] = set()
        # Dictionary of generic devices that have been created (and do not need creating again)
        self._device_created_set : set[str] = set()
        # A set of sensor IDs that are PIR/Camera and have an image
        self._image_created_set: set[int] = set()

        # Process the exclude sensor list
        tmp: list[int] | str | None = self.entry.data.get(CONF_EXCLUDE_SENSOR)
        self.exclude_sensor_list: list[int] = parse_int_list(tmp)
        self.logger.logstate_debug("Exclude sensor list = %s", self.exclude_sensor_list)

        # Process the exclude switch list
        tmp: list[int] | str | None = self.entry.data.get(CONF_EXCLUDE_SWITCH)
        self.exclude_switch_list: list[int] = parse_int_list(tmp)
        self.logger.logstate_debug("Exclude switch list = %s", self.exclude_switch_list)

        self.panel_event_log: PanelEventLogger = PanelEventLogger(
            hass=self.hass,
            panelident=self.panel_ident,
            entry=entry,
            logger=self.logger,
        )

    @property
    def disable_all_panel_commands(self) -> bool:  # noqa: D102
        v = EmulationMode(self.entry.data.get(CONF_EMULATION_MODE, EmulationMode.POWERLINK))
        return v == EmulationMode.MINIMAL

    @property
    def force_standard_mode(self) -> bool:  # noqa: D102
        # If disable all commands then force standard is set to True
        if self.disable_all_panel_commands:
            return True
        v = EmulationMode(self.entry.data.get(CONF_EMULATION_MODE, EmulationMode.POWERLINK))
        return v == EmulationMode.STANDARD


    def setup_visonic_entity(
        self, specific_domain: str, data: Any
    ):  # param is the parameter passed to the creating function
        """Setup a platform and add an entity using the dispatcher."""
        entry_id = self.entry.entry_id
        async_dispatcher_send(
            self.hass, f"{DOMAIN}_{entry_id}_add_{specific_domain}", data
        )

    def setup_cloud_connection_sensors(self) -> None:
        """Create cloud and panel connection diagnostic sensors once."""
        if self._created_cloud_connection_sensors:
            return
        self._created_cloud_connection_sensors = True
        self.setup_visonic_entity(
            "cloud_connection", getAlarmPanelUniqueIdent(self.panel_ident)
        )

    def setup_connection_sensor(self) -> None:
        """Create the direct panel connection diagnostic sensor once."""
        if (
            self.entry.data.get(CONF_TYPE) == DeviceType.CLOUD
            or self._created_connection_sensor
        ):
            return
        self._created_connection_sensor = True
        self.setup_visonic_entity(
            "connection", getAlarmPanelUniqueIdent(self.panel_ident)
        )

    def set_alarm_device_information(self, model: str | Sentinel = Undefined) -> str:
        """Set the alarm panel device information in Home Assistant."""
        device_registry = dr.async_get(self.hass)
        device = device_registry.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, getAlarmPanelUniqueIdent(self.panel_ident))},
            name=getAlarmPanelUniqueIdent(self.panel_ident),
            manufacturer=MANUFACTURER,
            model=model,
        )
        self._alarm_device_id = device.id
        return device.id

    def _get_alarm_device_id(self) -> str:
        if self._alarm_device_id is None:
            return self.set_alarm_device_information()
        return self._alarm_device_id

    def create_alarm_panel(self, piu: set[int] | None = None) -> AlarmPanelData:
        """On startup we create a sensor to report progress and status."""
        panel_unique_id = getAlarmPanelUniqueIdent(self.panel_ident)
        siren_id = 1  # Siren number 1
        siren_name = create_siren_unique_id(self.panel_ident, siren_id)
        apd = AlarmPanelData(panel_unique_id, piu, siren_id, siren_name)

        if self.disable_all_panel_commands:
            self.logger.logstate_info(
                "Creating Sensor for Alarm indications: %s", str(apd)
            )
            self.setup_visonic_entity(Platform.SENSOR, apd)
        else:
            self.logger.logstate_info("Creating Alarm Panel Entities: %s", str(apd))
            self.setup_visonic_entity(Platform.ALARM_CONTROL_PANEL, apd)
        return apd

    async def async_setup_alarm_panel(self, piu: set[int] | None):
        """Setup the alarm panel (async)."""
        # This sets up the Alarm Panel, or the Sensor to represent a panel state
        #   It is called from multiple places, the first one wins
        async with self.visonic_alarm_setup_lock:
            if not self._createdAlarmPanel:
                self._createdAlarmPanel = True
                self.setup_connection_sensor()
                #model = self.visonicProtocol.getPanelModel()
                apd: AlarmPanelData = self.create_alarm_panel(piu)
                if not self.disable_all_panel_commands:
                    self.setup_visonic_entity(Platform.SIREN, apd)
                    puid = apd.identifier
                    self.setup_visonic_entity(
                        Platform.BINARY_SENSOR,
                        [
                            # device_id not used for panel sensors
                            BinarySensorData(
                                identifier=puid,
                                device_id=-1,
                                sensor_definition=VisonicBinarySensorKey.PANEL_BATTERY,
                                initial_state=None,
                            ),
                            BinarySensorData(
                                identifier=puid,
                                device_id=-1,
                                sensor_definition=VisonicBinarySensorKey.PANEL_PROBLEM,
                                initial_state=None,
                            ),
                            BinarySensorData(
                                identifier=puid,
                                device_id=-1,
                                sensor_definition=VisonicBinarySensorKey.PANEL_TAMPER,
                                initial_state=None,
                            ),
                        ],
                    )

    def rationalise_ha_devices(self, force: bool):
        """Rationalise Home Assistant devices and entities to remove any that are no longer valid."""

        if not force and self.rationalised_ha_devices:
            return

        entry_id = self.entry.entry_id
        self.rationalised_ha_devices = True

        entity_reg = er.async_get(self.hass)
        device_reg = dr.async_get(self.hass)

        # All entities created by this config entry
        entities = er.async_entries_for_config_entry(entity_reg, entry_id)

        entity_types = {"z", "x", "d", "kf", "kp", "kt", "du", "rp"}

        etype_pattern = "|".join(
            map(re.escape, sorted(entity_types, key=len, reverse=True))
        )

        panel = rf"p{self.panel_ident}_" if self.panel_ident > 0 else ""
        _reg_pattern = re.compile(
            rf"{DOMAIN}_{panel}"
            rf"(?P<etype>{etype_pattern})"
            r"(?P<id>\d{1,2})"
            r"[_a-z]*"
        )

        for entity in entities:
            uid = entity.unique_id
            if uid and (m := _reg_pattern.fullmatch(uid)):
                entity_type = m["etype"]
                visonic_id = int(m["id"])
                if entity_type == "z":
                    valid = visonic_id in self._sensor_dict
                    if not valid:
                        self._sensor_created_set.discard(visonic_id)
                    if (
                        entity.domain == Platform.BINARY_SENSOR
                        and uid.endswith("_trigger")
                    ):
                        valid = False
                elif entity_type == "x":
                    valid = visonic_id in self._switch_dict
                    if not valid:
                        self._switch_created_set.discard(visonic_id)
                elif entity_type in entity_types:
                    valid = any(
                        device.id == visonic_id
                        and (
                            entity_type == "d"
                            or self.create_device_type(device).casefold() == entity_type
                        )
                        for device in self._device_dict.values()
                    )
                else:
                    continue

                if not valid:
                    self.logger.logstate_info("Deleting entity from HA %s", uid)
                    device_id = entity.device_id
                    entity_reg.async_remove(entity.entity_id)
                    if device_id is not None:
                        remaining = [
                            e
                            for e in er.async_entries_for_device(entity_reg, device_id)
                            if e.entity_id != entity.entity_id
                        ]
                        if not remaining:
                            self.logger.logstate_debug(
                                "Deleting empty device from HA %s", device_id
                            )
                            device_reg.async_remove_device(device_id)

        self._device_created_set.intersection_update(self._device_dict)

    def _delete_from_device_registry(self, identifier) -> bool:
        device_registry = dr.async_get(self.hass)
        # delete
        retval = False

        dev = device_registry.async_get_device_by_identifier(
            identifier=identifier,
            config_entry_id=self.entry.entry_id
        )
        #dev = device_registry.async_get_device(identifiers=identifiers)

        if dev:
            device_registry.async_remove_device(dev.id)
            retval = True
        else:
            self.logger.logstate_debug("Sensor %s not deleted", identifier)
        self.rationalise_ha_devices(True)
        return retval

    def create_image_entity(self, zsd: ZoneSensorData):
        """Create an image entity for a camera sensor."""
        # The issue is that PIR Sensors could be detected and created without knowing that it's a Camera PIR Sensor until too late
        # We might not know the sensor type when we first startup, could be standard mode or whatever
        #self.logger.logstate_debug("Adding Sensor Image %s", zsd.device_id)
        if zsd.device_id not in self._image_created_set:
            self._image_created_set.add(zsd.device_id)
            # The connection to the panel allows interaction with the sensor, including asking to get the image from a camera
            self.setup_visonic_entity(Platform.IMAGE, zsd)
            self.setup_visonic_entity(Platform.BUTTON, zsd)

    def sensor_create_entities(self, sensor: SensorState, identifier: str):
        """Create sensor entities."""
        # Create entities attached to the device, binary_sensor, select
        binary_entities = []
        float_entities = []

        event_entities = []
        for ent in sensor.sensor_type.entities:
            if isinstance(ent, VisonicFloatSensorKey):
                float_entities.append(
                    FloatSensorData(
                        identifier=identifier,
                        device_id=sensor.id,
                        sensor_definition=ent,
                        initial_state=None,
                    )
                )
            elif isinstance(ent, VisonicBinarySensorKey):
                binary_entities.append(
                    BinarySensorData(
                        identifier=identifier,
                        device_id=sensor.id,
                        sensor_definition=ent,
                        initial_state=None,
                    )
                )

            elif isinstance(ent, VisonicEventKey):
                event_entities.append(
                    EventData(
                        identifier=identifier,
                        device_id=sensor.id,
                        event_definition=ent,
                        sensor_type=sensor.sensor_type.type,
                    )
                )
        if len(binary_entities) > 0:
            self.setup_visonic_entity(Platform.BINARY_SENSOR, binary_entities)
        if len(float_entities) > 0:
            self.setup_visonic_entity(Platform.SENSOR, float_entities)

        if len(event_entities) > 0:
            self.setup_visonic_entity(Platform.EVENT, event_entities)
        # If master_include_bypass and the user has allowed sensors to be bypassed, then create select entities
        esb = to_bool(self.entry.options.get(CONF_ENABLE_SENSOR_BYPASS, False))
        if esb and not self.force_standard_mode:
            # The connection to the panel allows interaction with the sensor, including the arming/bypass of the sensors
            zsd = ZoneSensorData(identifier=identifier, device_id=sensor.id)
            self.setup_visonic_entity(Platform.SELECT, zsd)

    def sensor_update_or_create(
        self,
        sensor: SensorState,
    ) -> bool:
        """Create new Sensor."""
        if sensor is None or sensor.id is None:
            return False
        if sensor.id not in self.exclude_sensor_list:
            identifier = create_sensor_unique_id(self.panel_ident, sensor.id)
            if sensor.id not in self._sensor_dict:
                # Create
                d = create_sensor_label(sensor.id)
                identifiers = {(DOMAIN, identifier)}
                device_registry = dr.async_get(self.hass)
                s = f"{sensor.sensor_type.name} Sensor"
                n = (
                    f"Visonic {d}"
                    if self.panel_ident == 0
                    else f"Visonic P{self.panel_ident} {d}"
                )

                # Look up the area and assign the area to the sensor
                area_reg = ar.async_get(self.hass)
                area_map = {area.id: area.name for area in area_reg.async_list_areas()}
                suggested_area: str | Sentinel | None = Undefined
                loc0 = (
                    sensor.location[0].casefold()
                    if sensor.location is not None
                    else "area_undefined_so_do_not_match_the_area"
                )
                loc1 = (
                    sensor.location[1].casefold()
                    if sensor.location is not None
                    else "area_undefined_so_do_not_match_the_area"
                )
                for areavalue in area_map.values():
                    # casefold is similar to lower but can be used with different languages
                    if loc0 == areavalue.casefold() or loc1 == areavalue.casefold():
                        suggested_area = areavalue
                        break

                # get/create the device registry entry for the sensor
                _dev = device_registry.async_get_or_create(
                    config_entry_id=self.entry.entry_id,
                    identifiers=identifiers,
                    name=n,
                    manufacturer=MANUFACTURER,
                    model=s.title().replace("_", " "),
                    suggested_area=suggested_area,
                    model_id=sensor.sensor_type.name,
                    via_device_id=self._get_alarm_device_id(),
                )

                self.logger.logstate_info(
                    "Adding Sensor identifier %s with name %s", identifier, n
                )
                self._sensor_dict[sensor.id] = sensor
                if sensor.id not in self._sensor_created_set:
                    self._sensor_created_set.add(sensor.id)
                    # Create the sensor entities except the image entity
                    self.sensor_create_entities(sensor, identifier)

            if sensor.id in self._sensor_dict:
                # update
                self._sensor_dict[sensor.id] = sensor
                if (
                    not self.disable_all_panel_commands
                    and self.entry.data.get(CONF_TYPE) != DeviceType.CLOUD
                    and sensor.id not in self._image_created_set
                    and sensor.sensor_type.type == AlarmSensorType.CAMERA
                ):
                    # Create the image entity as required for the camera
                    zsd = ZoneSensorData(identifier=identifier, device_id=sensor.id)
                    self.create_image_entity(zsd)
                    if not self.created_download_active_sensor:
                        self.created_download_active_sensor = True
                        puid = getAlarmPanelUniqueIdent(self.panel_ident)
                        self.setup_visonic_entity(
                            Platform.BINARY_SENSOR,
                            BinaryImageDownloadData(identifier=puid),
                        )

                if sensor.has_image and sensor.image_data is not None:
                    self.image_manager.set_sensor_jpeg(
                        sensor.id, sensor.image_data, sensor.image_is_audio
                    )

            return True
        self.logger.logstate_debug("Sensor %s in exclusion list or None", sensor.id)
        return False

    def delete_sensor(
        self,
        sid: int,
    ) -> bool:
        """Delete Sensor."""
        if sid is not None and sid in self._sensor_dict:
            unique_id = create_sensor_unique_id(self.panel_ident, sid)
            self._delete_from_device_registry(identifier=(DOMAIN, unique_id))
            self._sensor_dict.pop(sid, None)
            self._sensor_created_set.discard(sid)
            self._image_created_set.discard(sid)
            self.image_manager.delete_all_sensor_jpeg(sid)
            self.logger.logstate_debug("Sensor %s to be deleted, also need to delete the select entity if it was created", sid)
            return True
        self.logger.logstate_debug("Sensor %s in exclusion list or None", sid)
        return False

    def switch_update_or_create(
        self,
        switch: SwitchState,
    ) -> bool:
        """Create new Switch."""
        if switch is None or switch.id is None:
            return False
        if switch.id not in self.exclude_switch_list:
            if switch.id not in self._switch_dict:
                # Create
                identifier = create_switch_unique_id(self.panel_ident, switch.id)
                d = create_switch_label(switch.id)
                identifiers = {(DOMAIN, identifier)}
                device_registry = dr.async_get(self.hass)
                n = (
                    f"Visonic {d}"
                    if self.panel_ident == 0
                    else f"Visonic P{self.panel_ident} {d}"
                )
                _dev = device_registry.async_get_or_create(
                    config_entry_id=self.entry.entry_id,
                    identifiers=identifiers,
                    name=n,
                    manufacturer=MANUFACTURER,
                    model=(
                        switch.model.replace("_", " ")
                        if switch.model is not None
                        else "Unknown"
                    ),
                    via_device_id=self._get_alarm_device_id(),
                )
                #self.logger.logstate_debug(f"Adding Switch {switch.id=}")
                self.logger.logstate_info(
                    "Adding Switch identifier %s with name %s", identifier, n
                )
                self._switch_dict[switch.id] = switch
                if switch.id not in self._switch_created_set:
                    self._switch_created_set.add(switch.id)
                    self.setup_visonic_entity(
                        Platform.SWITCH,
                        ZoneSensorData(identifier=identifier, device_id=switch.id),
                    )
            if switch.id in self._switch_dict:
                # update
                self._switch_dict[switch.id] = switch
            return True
        self.logger.logstate_debug("Switch %s in exclusion list", switch.id)
        return False

    def delete_switch(
        self,
        sid: int,
    ) -> bool:
        """Delete Sensor."""
        if sid is not None and sid in self._switch_dict:
            unique_id = create_switch_unique_id(self.panel_ident, sid)
            self._delete_from_device_registry(identifier=(DOMAIN, unique_id))
            self._switch_dict.pop(sid, None)
            self._switch_created_set.discard(sid)
            self.logger.logstate_debug("Switch %s deleted", sid)
            return True
        self.logger.logstate_debug("Switch %s in exclusion list or None", sid)
        return False

    def create_device_type(self, device: DeviceState) -> str:
        """Create a device name string."""
        dt = device.device_type.lower()
        mapping = {
            "fob": "KF",
            "pad1": "KP",
            "pad2": "KT",
            "keypad": "KP",
            "wireless_commander": "KP",
            "repeater": "RP",
            "siren": "S",
        }
        for needle, prefix in mapping.items():
            if needle in dt:
                return f"{prefix}"
        return "DU"

    def device_update_or_create(
        self,
        device: DeviceState,
    ) -> bool:
        """Create new Device."""
        # cannot do anything with "device" other than assign it to self._device_dict[did]
        # if not create (delete) then device does not need to be passed in
        if device is None or device.id is None or not device.device_uid:
            return False
        device_uid = device.device_uid
        if device_uid not in self._device_dict:
            # Create
            prefix = self.create_device_type(device)
            identifier = create_device_unique_id(self.panel_ident, prefix, device.id)
            d = create_device_label(prefix, device.id)
            identifiers = {(DOMAIN, identifier)}
            device_registry = dr.async_get(self.hass)
            n = (
                f"Visonic {d}"
                if self.panel_ident == 0
                else f"Visonic P{self.panel_ident} {d}"
            )
            _dev = device_registry.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers=identifiers,
                name=n,
                manufacturer=MANUFACTURER,
                model=(
                    device.model.replace("_", " ")
                    if device.model is not None
                    else "Unknown"
                ),
                via_device_id=self._get_alarm_device_id(),
            )
            #self.logger.logstate_debug(f"Adding {device.name} {device.id}")
            self.logger.logstate_info(
                "Adding Device identifier %s with name %s", identifier, n
            )
            self._device_dict[device_uid] = device
            if device_uid not in self._device_created_set:
                self._device_created_set.add(device_uid)
                if device.device_type.casefold() in {
                    "repeater",
                    "wireless_commander",
                }:
                    sensor_definitions = [
                        VisonicBinarySensorKey.DEVICE_BATTERY,
                        VisonicBinarySensorKey.DEVICE_PROBLEM,
                        VisonicBinarySensorKey.DEVICE_TAMPER,
                    ]
                    self.setup_visonic_entity(
                        Platform.BINARY_SENSOR,
                        [
                            BinarySensorData(
                                identifier=identifier,
                                device_id=device_uid,
                                sensor_definition=definition,
                                initial_state=None,
                            )
                            for definition in sensor_definitions
                        ],
                    )
                else:
                    self.setup_visonic_entity(
                        Platform.BINARY_SENSOR,
                        BinarySensorData(
                            identifier=identifier,
                            device_id=device_uid,
                            sensor_definition=VisonicBinarySensorKey.DEVICE_BATTERY,
                            initial_state=None,
                        ),
                    )
        if device_uid in self._device_dict:
            self._device_dict[device_uid] = device
            return True
        return False

    def delete_device(
        self,
        device_uid: str | int,
    ) -> bool:
        """Delete Sensor."""
        if isinstance(device_uid, int):
            device = next(
                (item for item in self._device_dict.values() if item.id == device_uid),
                None,
            )
            if device is None:
                return False
            device_uid = device.device_uid
        if device_uid in self._device_dict:
            device = self._device_dict[device_uid]
            unique_id = create_device_unique_id(
                self.panel_ident, self.create_device_type(device), device.id
            )
            self._delete_from_device_registry(identifier=(DOMAIN, unique_id))
            self._device_dict.pop(device_uid, None)
            self._device_created_set.discard(device_uid)
            self.logger.logstate_debug("Device %s deleted", device_uid)
            return True
        return False

    def get_sensors_to_bypass(self, parts: int | set[int] | None) -> set[int]:
        """Determine the list of sensors that are open and not already bypassed, in order to arm the panel."""
        if isinstance(parts, int):
            parts = None if parts == PARTITION_ID_WHEN_BASE else [parts]
        return {
            sid
            for sid, sensor in self._sensor_dict.items()
            if (parts is None or bool(sensor.partition & set(parts)))
            and not sensor.bypass
            and sensor.status
        }

    def populateSensorDictionary(self) -> dict[str, list[str]]:
        """Create the sensor dict."""
        datadict: dict[str, list[str]] = {
            "open": [],
            "bypass": [],
            "tamper": [],
            "zonetamper": [],
        }

        base = Platform.BINARY_SENSOR + "."
        for sid, sensor in self._sensor_dict.items():
            entname = create_sensor_unique_id(self.panel_ident, sid)
            if sensor.status:
                datadict["open"].append(base + entname)
            if sensor.bypass:
                datadict["bypass"].append(base + entname)
            if sensor.tamper:
                datadict["tamper"].append(base + entname)
            if sensor.zonetamper:
                datadict["zonetamper"].append(base + entname)
        return datadict

    async def async_get_zone_switch_info(self, valid: bool) -> dict[str, Any]:
        """Service call get open zones in the panel."""
        # Create a dictionary of name, sensor   from  id, sensor
        sensors_info = [
            (Platform.BINARY_SENSOR + "." + create_sensor_unique_id(self.panel_ident, sid), sensor)
            for sid, sensor in self._sensor_dict.items()
        ]
        switches = [
            (Platform.SWITCH + "." + create_switch_unique_id(self.panel_ident, sid))
            for sid in self._switch_dict
            if valid
        ]
        return {
            "valid": valid,
            "sensors": [ent for ent, _ in sensors_info if valid],
            "batterylow": [ent for ent, s in sensors_info if valid and s.low_battery],
            "open": [ent for ent, s in sensors_info if valid and s.status],
            "bypass": [ent for ent, s in sensors_info if valid and s.bypass],
            "switches": switches,
        }

    def sensor_state(self) -> dict[int, SensorState]:
        """Return a dict of all the sensors as_dict."""
        return self._sensor_dict

    def switch_state(self) -> dict[int, SwitchState]:
        """Return a dict of all the sensors as_dict."""
        return self._switch_dict

    def device_state(self) -> dict[str, DeviceState]:
        """Return a dict of all the sensors as_dict."""
        return self._device_dict
