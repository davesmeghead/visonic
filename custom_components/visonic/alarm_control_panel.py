"""Create a connection to a Visonic PowerMax or PowerMaster Alarm System (Alarm Panel Control)."""

import logging

from homeassistant.components.alarm_control_panel import AlarmControlPanelEntity
from homeassistant.components.alarm_control_panel.const import (
    AlarmControlPanelEntityFeature,
    CodeFormat,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import (
    CONF_ARM_CODE_AUTO,
    CONF_ARM_CODE_AUTO_KEYPAD_ENTITY,
    CONF_ARM_HOME_ENABLED,
    CONF_ARM_NIGHT_ENABLED,
    CONF_ENABLE_KEYPAD_ALARM_ENTITY,
    CONF_ENABLE_SENSOR_BYPASS,
    CONF_INSTANT_ARM_AWAY,
    CONF_INSTANT_ARM_HOME,
    DOMAIN,
    MANUFACTURER,
    PARTITION_ID_WHEN_BASE,
    PARTITION_NAME_TEMPLATE,
    PARTITION_NAME_TEMPLATE_SUFFIX,
    TEXT_CLIENT_VERSION,
    TRANSLATE_EXCEPTION_DISARM_CODE_NOT_ENTERED,
    VISONIC_TRANSLATION_KEY,
)
from .coordinator_base import VisonicCoordinator
from .exceptions import VisonicException
from .utils import to_bool
from .visonic_data_types import VisonicCoordinatorData, VisonicPanelData
from .visonic_entity_types import AlarmPanelData
from .visonic_types import (
    AlarmCommandStatus,
    AlarmPanelCommand,
    AvailableNotifications,
    CommandResult,
    PanelCondition,
    PanelStateData,
)

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the alarm control panel."""

    @callback
    def async_add_alarm(alarm_data: AlarmPanelData) -> None:
        """Add Visonic Alarm Panel."""
        vcd: VisonicPanelData = entry.runtime_data
        if vcd:
            # Create a list of alarm panels with the user settings for showing keypad
            entities: list[VisonicAlarm] = [
                e
                for e in vcd.coordinator.alarm_control_panel_setup(
                    entry=entry, ref=0, piu=alarm_data.partitions, identifier=alarm_data.identifier, show_keypad=False
                )
                if isinstance(e, VisonicAlarm)  # They should be but this makes certain
            ]
            do_keypad: bool = entry.data.get(CONF_ENABLE_KEYPAD_ALARM_ENTITY, False)
            # Only add the extra entities if it's enabled in the config
            if do_keypad:
                _LOGGER.info("Adding experimental keypad alarm panel entities")
                # Add to list of alarm panels for showing keypad
                entities.extend([
                    e
                    for e in vcd.coordinator.alarm_control_panel_setup(
                        entry=entry, ref=1, piu=alarm_data.partitions, identifier=alarm_data.identifier, show_keypad=True
                    )
                    if isinstance(e, VisonicAlarm)  # They should be but this makes certain
                ])
            if entities:
                async_add_entities(entities, True)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, f"{DOMAIN}_{entry.entry_id}_add_{Platform.ALARM_CONTROL_PANEL}", async_add_alarm
        )
    )


class VisonicAlarm(
    CoordinatorEntity[VisonicCoordinator], AlarmControlPanelEntity
):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Visonic alarm control panel."""

    _unrecorded_attributes = frozenset(
        {
            TEXT_CLIENT_VERSION,
        }
    )

    def __init__(self, entry: ConfigEntry, partition: int | None, identifier: str, show_keypad: bool):
        """Initialize a Visonic security alarm."""
        vcd: VisonicPanelData = entry.runtime_data
        vc: VisonicCoordinator = vcd.coordinator
        if vc is None:
            raise VisonicException("Alarm has been given invalid coordinator", 101)
        super().__init__(coordinator=vc)
        self._entry = entry
        self._panel_id = vcd.panel_id
        self.show_keypad = show_keypad
        self.last_event_name = None

        self._partition = partition
        if show_keypad:
            self._panel_ident: str = identifier + "_keypad"
        else:
            self._panel_ident = identifier
        if partition is None:
            self._partition_set = None
            self.coordinator.log.logstate_info("[__init__] Setting primary sensor")
            if show_keypad:
                self._attr_name = "Keypad"
                self._name: str = self._panel_ident + "_main_panel_keypad"
            else:
                self._attr_name = ""
                self._name = self._panel_ident + "_main_panel"
        else:
            self._partition_set = {partition}
            if show_keypad:
                self._attr_name = f"Partition {partition + 1} (Keypad)"
                self._name = PARTITION_NAME_TEMPLATE_SUFFIX.format(
                    panel_ident=self._panel_ident,
                    partition_index=partition + 1,
                    suffix="Keypad",
                )
            else:
                self._attr_name = f"Partition {partition + 1}"
                self._name = PARTITION_NAME_TEMPLATE.format(
                    panel_ident=self._panel_ident, partition_index=partition + 1
                )
            self.coordinator.set_partition_name(
                partition=partition, panel_entity_name=self._name
            )
            self.coordinator.log.logstate_info(
                "[__init__] Setting partition %s", partition + 1
            )

        self._attr_unique_id = slugify(self._name)
        self._attr_should_poll = False
        self._attr_translation_key = VISONIC_TRANSLATION_KEY
        self.armcode = "Unknown"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer=MANUFACTURER,
        )
        self.panel_state_data: PanelStateData = PanelStateData()
        self.update_local(entry)
        self.coordinator.ive_been_created()

    def _update_panel_state(self) -> None:
        """Refresh cached panel state from the coordinator."""
        if not self.coordinator:
            _LOGGER.warning(
                "Coordinator not ready for alarm panel %s yet it should be by now.",
                self._name,
            )
            self.panel_state_data = PanelStateData()
            return
        self.panel_state_data = self.coordinator.get_panel_and_partition_state(
            self._partition
        )

    @property
    def isarmhome(self) -> bool:
        """Return whether arm home is enabled."""
        return to_bool(self._entry.options.get(CONF_ARM_HOME_ENABLED, True))

    @property
    def isarmnight(self) -> bool:
        """Return whether arm night is enabled."""
        return to_bool(self._entry.options.get(CONF_ARM_NIGHT_ENABLED, True))

    @property
    def isarmhomeinstant(self) -> bool:
        """Return whether instant arm home is enabled."""
        return to_bool(self._entry.options.get(CONF_INSTANT_ARM_HOME, False))

    @property
    def isarmawayinstant(self) -> bool:
        """Return whether instant arm away is enabled."""
        return to_bool(self._entry.options.get(CONF_INSTANT_ARM_AWAY, False))

    @property
    def isenablesensorbypass(self) -> bool:
        """Return whether sensor bypass is enabled."""
        return to_bool(self._entry.options.get(CONF_ENABLE_SENSOR_BYPASS))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh entity state after a coordinator update."""
        self._update_panel_state()
        self.update_local(self._entry)
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the coordinator has a successful update."""
        return self._attr_available and self.coordinator.last_update_success

    def set_as_base_panel(self) -> None:
        """Set this entity to represent all panel partitions."""
        self._partition = PARTITION_ID_WHEN_BASE
        self._partition_set = {0, 1, 2}
        self.coordinator.log.logstate_info(
            "Setting dumb panel  %s   %s",
            self._name,
            self._attr_unique_id,
        )

    # Respond to the user commands

    def log_state(self, message: str):
        """Log state."""
        self.coordinator.log.logstate_info(
            "[alarm control panel] partition %s, %s %s",
            self._partition_set,
            message,
            slugify(self._panel_ident),
        )

    async def async_alarm_disarm(self, code: str | None = None):
        """Send disarm command."""
        #self.log_state(f"disarm, {code=}")
        if self.code_format is not None and code is None:
            # Code required but user has selected the green tick without entering a string
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=TRANSLATE_EXCEPTION_DISARM_CODE_NOT_ENTERED,
                translation_placeholders={"entity": self.entity_id},
            )
        cr = await self.coordinator.send_command(
            slugify(self._panel_ident), AlarmPanelCommand.DISARM, code, self._partition_set
        )
        self.coordinator.process_command_result(cr)

    async def async_alarm_arm_night(self, code: str | None = None):
        """Send arm night command (Same as arm home)."""
        self.log_state("arm night")
        cr = await self.coordinator.send_command(
            slugify(self._panel_ident), AlarmPanelCommand.ARM_HOME_INSTANT, code, self._partition_set
        )
        self.coordinator.process_command_result(cr)

    async def async_alarm_arm_home(self, code: str | None = None):
        """Send arm home command."""
        command = (
            AlarmPanelCommand.ARM_HOME_INSTANT
            if self.isarmhomeinstant
            else AlarmPanelCommand.ARM_HOME
        )
        #self.log_state(f"{command.name.lower()},{code=}")
        cr = await self.coordinator.send_command(
            slugify(self._panel_ident), command, code, self._partition_set
        )
        self.coordinator.process_command_result(cr)

    async def async_alarm_arm_away(self, code: str | None = None):
        """Send arm away command."""
        command = (
            AlarmPanelCommand.ARM_AWAY_INSTANT
            if self.isarmawayinstant
            else AlarmPanelCommand.ARM_AWAY
        )
        self.log_state(command.name.lower())
        cr = await self.coordinator.send_command(
            slugify(self._panel_ident), command, code, self._partition_set
        )
        self.coordinator.process_command_result(cr)

    async def async_alarm_trigger(self, code: str | None = None):
        """Send alarm trigger command."""
        self.log_state("trigger")
        data: VisonicCoordinatorData = self.coordinator.data
        if data.ispowermaster:
            cr = await self.coordinator.send_command(
                slugify(self._panel_ident), AlarmPanelCommand.TRIGGER, code, self._partition_set
            )
            self.coordinator.process_command_result(cr)
            return
        cr = CommandResult(
            status=AlarmCommandStatus.FAIL_PANEL_CONFIG_PREVENTED,
            notify=AvailableNotifications.COMMAND,
            message="Attempt to trigger alarm from a PowerMax panel",
            panel=PanelCondition.COMMAND_REJECTED,
        )
        self.coordinator.process_command_result(cr)

    async def async_alarm_arm_vacation(self, code: str | None = None):
        """Send arm vacation command."""
        _LOGGER.debug("Alarm Panel Vacation Mode Not Yet Implemented")

    async def async_alarm_arm_custom_bypass(self, code: str | None = None) -> None:
        """Arm Away whilst Bypassing Open sensors."""
        cr = await self.coordinator.send_command(
            slugify(self._panel_ident), AlarmPanelCommand.ARM_AWAY_BYPASS, code, self._partition_set
        )
        self.coordinator.process_command_result(cr)

    # Implement the abstract class
    #   Update local variables accordingly, self.async_write_ha_state() is called outside
    def update_local(self, entry: ConfigEntry):
        """Update Panel Settings for Alarms (called automatically by base logic)."""

        # Update HA attributes from PanelStateData
        self._attr_extra_state_attributes = self.panel_state_data.attributes
        self._attr_alarm_state = self.panel_state_data.alarm_state
        self._attr_available = self.panel_state_data.connected
        #_LOGGER.info(f"[alarm control panel update]  _attr_available {self._attr_available}    _attr_alarm_state {self._attr_alarm_state}      keypad={self.panel_state_data.show_keypad}")

        if self.panel_state_data.connected:
            if self.show_keypad:
                # Keypad Panel Entity
                self._attr_code_arm_required = not to_bool(entry.options.get(CONF_ARM_CODE_AUTO_KEYPAD_ENTITY, False))
                self._attr_code_format = CodeFormat.NUMBER
            else:
                # Normal Panel Entity
                self._attr_code_arm_required = not to_bool(entry.options.get(CONF_ARM_CODE_AUTO, False))
                self._attr_code_format = None if self.panel_state_data.achieved_powerlink else CodeFormat.NUMBER

            #sf = AlarmControlPanelEntityFeature(0)
            sf = AlarmControlPanelEntityFeature.ARM_AWAY        # add this unconditionally
            #sf |= AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS if self.isenablesensorbypass else 0
            sf |= AlarmControlPanelEntityFeature.ARM_HOME if self.isarmhome else 0
            sf |= AlarmControlPanelEntityFeature.ARM_NIGHT if self.isarmnight else 0
            sf |= AlarmControlPanelEntityFeature.TRIGGER if self.panel_state_data.is_power_master else 0
            self._attr_supported_features = sf

            if (
                self.panel_state_data.last_event_name is not None
                and self._attr_changed_by != self.panel_state_data.last_event_name
            ):
                self._attr_changed_by = self.panel_state_data.last_event_name

            #_LOGGER.info(f"[alarm control panel update]   attr name {self._attr_name}  code format {self._attr_code_format}  code arm reqd {self._attr_code_arm_required}")

        else:
            self._attr_supported_features = AlarmControlPanelEntityFeature(0)
            self._attr_code_format = CodeFormat.NUMBER

    # The following 4 functions are copied from the alarm control panel to change cached_property to property

    @property
    def code_format(self) -> CodeFormat | None:
        """Code format or None if no code is required."""
        #_LOGGER.info(f"[alarm control panel func]  code format {self._attr_code_format}")
        return self._attr_code_format

    @property
    def changed_by(self) -> str | None:
        """Last change triggered by."""
        return self._attr_changed_by

    @property
    def code_arm_required(self) -> bool:
        """Whether the code is required for arm actions."""
        #_LOGGER.info(f"[alarm control panel func]  code arm reqd {self._attr_code_arm_required}")
        return self._attr_code_arm_required

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        """Return the list of supported features."""
        return self._attr_supported_features
