"""Visonic Coordinator class."""

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import slugify

from .const import (
    CONF_ENABLE_REMOTE_ARM,
    CONF_ENABLE_REMOTE_DISARM,
    PARTITION_ID_WHEN_BASE,
    PIN_REGEX,
    TEXT_DISCONNECTION_COUNT,
    TEXT_LAST_DISCONNECTION_TIME,
    TEXT_LAST_INTERRUPTION_DURATION,
    TEXT_LAST_RECONNECTION_TIME,
    TEXT_RECONNECT_ATTEMPT_REASON,
    TEXT_RECONNECT_ATTEMPTS,
)
from .coordinator_base import VisonicCoordinator
from .direct.ha_adapter import HomeAssistantVisonicClient
from .exceptions import VisonicException
from .log_events import logEvents
from .utils import getAlarmPanelUniqueIdent, to_bool
from .visonic_data_types import VisonicConfigEntry, VisonicCoordinatorData
from .visonic_types import (
    AlarmCommandStatus,
    AlarmPanelCommand,
    AlarmPanelStatus,
    AlarmSwitchCommand,
    AvailableNotifications,
    CommandResult,
    PanelCondition,
    PanelStateData,
)

# _LOGGER = logging.getLogger(__name__)

# ARM/DISARM commands
ARM_DISARM_COMMANDS = {
    AlarmPanelCommand.DISARM,
    AlarmPanelCommand.ARM_HOME,
    AlarmPanelCommand.ARM_AWAY,
    AlarmPanelCommand.ARM_HOME_INSTANT,
    AlarmPanelCommand.ARM_AWAY_INSTANT,
    AlarmPanelCommand.ARM_HOME_BYPASS,
    AlarmPanelCommand.ARM_AWAY_BYPASS,
}

POWERMASTER_COMMANDS = {
    AlarmPanelCommand.MUTE,
    AlarmPanelCommand.TRIGGER,
    AlarmPanelCommand.FIRE,
    AlarmPanelCommand.EMERGENCY,
    AlarmPanelCommand.PANIC,
}


def _isoformat_timestamp(value: datetime | None) -> str | None:
    """Serialize a library timestamp for Home Assistant state attributes."""
    return value.isoformat() if value is not None else None


class VisonicDirectCoordinator(VisonicCoordinator):
    """Visonic Coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: VisonicConfigEntry,
        panel_id: int,
        event_logger: logEvents,
    ) -> None:
        """Initialse."""
        # Manually update (async_handle_client_update) for significant changes in state and some attributes
        #       i.e. push data in to HA
        # Use auto (_async_update_data) for minor updates to entity attributes every 60 seconds
        # Also, for both manual and auto, only call the handlers when data changes

        super().__init__(
            hass,
            entry,
            panel_id=panel_id,
            lo=event_logger,
            update_interval=60,
            always_update=False,
        )

        self._client: HomeAssistantVisonicClient = HomeAssistantVisonicClient(
            hass=hass,
            entry=entry,
            diagnostics=event_logger,
            force_standard_mode=self.force_standard_mode,
            disable_all_panel_commands=self.disable_all_panel_commands,
            platform_manager=self.platform_manager,
            panelident=panel_id,
            state_changed_callback=self.state_changed_callback,
        )
        self._event_logger = event_logger

    def ive_been_created(self):
        """Called when certain entities are first initialised to make sure they get the latest data."""
        try:
            if self.state_changed_callback:
                self.state_changed_callback()
        except Exception as err:
            raise VisonicException(
                "Client not created properly",
                code=300,
                original_exception=err,
            ) from err

    def hasStarted(self) -> bool:
        """Has the system started?"""
        return self._client.hasStarted()

    async def get_diagnostic_data(self) -> dict[str, Any]:
        """Build and return the diagnostics data for this panel."""
        if not self._client:
            return {
                "integration connected": "no",
                "panel connected": "no",
                "deep_history": self._event_logger.get_important_strlog(),
                "recent_history": self._event_logger.get_str_log(),
            }
        try:
            data: VisonicCoordinatorData | None = self.data
            return {
                "integration connected": "yes",
                "panel connected": (
                    "yes"
                    if data is not None and data.connected
                    else "no"
                    if data is not None
                    else "unknown"
                ),
                "visonic": data.as_dict(convert_to_name=True)
                if data is not None
                else None,
                "deep_history": self._event_logger.get_important_strlog(),
                "recent_history": self._event_logger.get_str_log(),
            }
        except Exception as err:
            raise VisonicException(
                "Get Diagnostic data failed",
                code=400,
                original_exception=err,
            ) from err

    # =======================================================================================================
    # ============ These 3 functions are panel connection commands : connect, reconnect and stop ============
    # =======================================================================================================

    async def async_panel_connect(self) -> bool:
        """Make the client connection to the panel."""
        if self._stopping:
            return False
        # Refresh the data for the first pass
        await self.async_config_entry_first_refresh()
        if self._stopping:
            return False
        self.platform_manager.set_alarm_device_information()
        await asyncio.sleep(0.0)
        self.platform_manager.create_alarm_panel()
        async with self._command_lock:
            if self._stopping:
                return False
            return self._client.connect()

    async def async_service_panel_reconnect(self, call: ServiceCall | None):
        """Service call to re-connect the comms connection."""
        if self._stopping:
            return
        # This is callable from frontend and checks user permission
        try:
            if call is not None and call.context.user_id:
                # self._event_logger.logstate_debug(f"Checking user information for permissions: {call.context.user_id}")
                # Check security permissions (that this user has access to the alarm panel entity)
                await self.checkUserPermission(
                    call,
                    POLICY_CONTROL,
                    Platform.ALARM_CONTROL_PANEL
                    + "."
                    + slugify(getAlarmPanelUniqueIdent(self.panel_id)),
                )
            async with self._command_lock:
                if self._stopping:
                    return
                await self._client.async_restart(True)
        except (OSError, TimeoutError) as ex:
            # Do not cause a full Home Assistant Exception, keep it local here
            self._event_logger.logstate_warning(
                "........... async_service_panel_reconnect, caused exception %s",
                ex,
            )

    async def async_panel_stop(self):
        """Redirector to stop and unload the hub."""
        await self.async_prepare_shutdown()
        self.async_set_updated_data(None)  # clears update cycle
        async with self._command_lock:
            await self._client.async_panel_stop()

    # =======================================================================================================
    # ==== These 3 functions are commanded from alarm_control_panel and the 3 async service calls below =====
    # =======================================================================================================

    # the return value indicates whether any sensors needed to be bypassed
    async def send_command(
        self,
        entity_id: str,
        command: AlarmPanelCommand,
        code: str | None,
        partition_set: set[int] | None,  # needs to already be 0 based
    ) -> CommandResult:
        """Common send command function."""
        if self._stopping:
            return CommandResult(
                AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                AvailableNotifications.COMMAND,
                message="Panel coordinator is stopping",
                partitions=partition_set,
                eid=entity_id,
            )
        did_bypass = False

        is_valid, code = self.get_panel_pin_code(code=code)
        if not is_valid:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_CODE,
                AvailableNotifications.COMMAND,
                message="Invalid code",
                panel=PanelCondition.CHECK_ARM_DISARM_COMMAND,
                partitions=partition_set,
                eid=entity_id,
            )

        if self._client.is_power_master() and command in POWERMASTER_COMMANDS:
            async with self._command_lock:
                if self._stopping:
                    return CommandResult(
                        AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                        AvailableNotifications.COMMAND,
                        message="Panel coordinator is stopping",
                        eid=entity_id,
                    )
                return await self._client.send_command(
                    entity_id, command, code, None
                )

        if command in ARM_DISARM_COMMANDS:
            if not (
                (
                    command == AlarmPanelCommand.DISARM
                    and to_bool(
                        self.config_entry.options.get(CONF_ENABLE_REMOTE_DISARM, False)
                    )
                )
                or (
                    command != AlarmPanelCommand.DISARM
                    and to_bool(
                        self.config_entry.options.get(CONF_ENABLE_REMOTE_ARM, False)
                    )
                )
            ):
                return CommandResult(
                    AlarmCommandStatus.FAIL_USER_CONFIG_PREVENTED,
                    AvailableNotifications.COMMAND,
                    message="Request Arm/Disarm",
                    eid=entity_id,
                )

            if command in {
                AlarmPanelCommand.ARM_HOME_BYPASS,
                AlarmPanelCommand.ARM_AWAY_BYPASS,
            }:
                pl = self._client.get_partitions_in_use()
                part = (
                    PARTITION_ID_WHEN_BASE
                    if partition_set is None
                    or len(partition_set) == 3
                    or partition_set == pl
                    else list(partition_set)[0] + 1
                )
                result = await self.bypass_open_zones(part)
                if result.status != AlarmCommandStatus.SUCCESS:
                    return result
                command = (
                    AlarmPanelCommand.ARM_HOME
                    if command == AlarmPanelCommand.ARM_HOME_BYPASS
                    else AlarmPanelCommand.ARM_AWAY
                )
                did_bypass = True

            async with self._command_lock:
                if self._stopping:
                    return CommandResult(
                        AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                        AvailableNotifications.COMMAND,
                        message="Panel coordinator is stopping",
                        partitions=partition_set,
                        eid=entity_id,
                    )
                result: CommandResult = await self._client.send_command(
                    entity_id, command, code, partition_set
                )
            result.message = (
                f"Sent Command success {command}   entity_id {entity_id}"
                if result.status == AlarmCommandStatus.SUCCESS
                else f"Failed to send command {command}   entity_id {entity_id}"
            )
            if did_bypass:
                self._client.get_sensor_bypass_state(entity_id)
            if result.status == AlarmCommandStatus.SUCCESS:
                result.did_bypass = did_bypass
            return result
        return CommandResult(
            AlarmCommandStatus.FAIL_PANEL_CONFIG_PREVENTED,
            AvailableNotifications.COMMAND,
            message="Invalid Command for Panel",
            eid=entity_id,
        )

    async def send_bypass(
        self,
        entity_id: str,
        devid: int,
        bypass: bool,
        code: str | None,
    ) -> CommandResult:
        """Send bypass command."""
        if self._stopping:
            return CommandResult(
                AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                AvailableNotifications.BYPASS,
                message="Panel coordinator is stopping",
                eid=entity_id,
            )
        # Get pin code simple
        is_valid, code = self.get_panel_pin_code(code=code)
        if not is_valid:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_CODE,
                AvailableNotifications.BYPASS,
                message="Invalid pin",
                eid=entity_id,
            )
        partition_state: PanelStateData = self.get_panel_and_partition_state(
            PARTITION_ID_WHEN_BASE
        )
        async with self._command_lock:
            if self._stopping:
                return CommandResult(
                    AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                    AvailableNotifications.BYPASS,
                    message="Panel coordinator is stopping",
                    eid=entity_id,
                )
            result: CommandResult = await self._client.send_bypass(
                entity_id, devid, bypass, code, partition_state.panel_state
            )
        return result

    async def send_switch(
        self, entity_id: str, devid: int, command: AlarmSwitchCommand
    ) -> CommandResult:
        """Set the Switch/PGM switch."""
        async with self._command_lock:
            if self._stopping:
                return CommandResult(
                    AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                    AvailableNotifications.SWITCH,
                    message="Panel coordinator is stopping",
                    eid=entity_id,
                )
            return await self._client.send_switch(entity_id, devid, command)

    # =======================================================================================================
    # ======== Functions below this are the service calls and the Frontend controls from Home Assistant =====
    # =======================================================================================================

    def get_panel_pin_code(self, code: str | None):
        """Get code."""
        if code:
            if isinstance(code, str) and PIN_REGEX.match(code):
                # code has been provide and it validates
                return True, code
            # code has been provide and it does not validate
            return False, None
        if self._client.achieved_powerlink():
            # In powerlink so lower level code already has code
            return True, None
        self._event_logger.logstate_warning(
            f"Warning: [get_panel_pin_code] Valid 4 digit PIN not found, panelmode is {self._client.get_panel_mode().name}"
        )
        return False, None

    async def send_get_event_log(self, code: str | None) -> CommandResult:
        """Send get event log."""
        async with self._command_lock:
            if self._stopping:
                return CommandResult(
                    AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                    AvailableNotifications.EVENTLOG,
                    message="Panel coordinator is stopping",
                )
            await self._client.send_get_event_log(code=code)
        return None

    async def send_command_sensor_image(
        self, devid: int | None, eid: str | None, duration: int
    ) -> AlarmCommandStatus:
        """Send the command to the panel to get a camera image."""
        async with self._command_lock:
            if self._stopping:
                return AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION
            return await self._client.send_client_get_sensor_image(
                devid, eid, duration
            )

    async def create_state_snapshot(self) -> VisonicCoordinatorData:
        """Return complete snapshot of current state."""

        partitions = self._client.get_partitions_in_use() or {}
        no_of_partitions = max(1, len(partitions))  # for single panels do partition 0
        indices = range(no_of_partitions)
        connection_attributes = {
            TEXT_RECONNECT_ATTEMPTS: getattr(
                self._client, "reconnect_attempts", None
            ),
            TEXT_RECONNECT_ATTEMPT_REASON: getattr(
                self._client, "reconnect_attempt_reason", None
            ),
            TEXT_LAST_DISCONNECTION_TIME: _isoformat_timestamp(
                getattr(self._client, "last_disconnection_time", None)
            ),
            TEXT_LAST_RECONNECTION_TIME: _isoformat_timestamp(
                getattr(self._client, "last_reconnection_time", None)
            ),
            TEXT_LAST_INTERRUPTION_DURATION: getattr(
                self._client, "last_interruption_duration", None
            ),
        }
        if not self._client.is_panel_connected():
            disconnected = VisonicCoordinatorData(
                connected=False,
                statusdict={
                    TEXT_DISCONNECTION_COUNT: self._client.panel_disconnection_counter,
                    **connection_attributes,
                },
            )
            if self.data is None:
                return disconnected
            return replace(
                self.data,
                connected=False,
                statusdict={**self.data.statusdict, **disconnected.statusdict},
            )

        partition_armcode = {
            i: AlarmPanelStatus(self._client.get_partition_status(i).value)
            for i in indices
        }

        return VisonicCoordinatorData(
            connected=True,
            ispowermaster=self._client.is_power_master(),
            mode=self._client.get_panel_mode().name.lower(),
            achieved_powerlink=self._client.achieved_powerlink(),
            model=self._client.get_panel_model(),
            statusdict={
                TEXT_DISCONNECTION_COUNT: self._client.panel_disconnection_counter,
                **connection_attributes,
            },
            panelstate=self._client.get_panel_status_dict(),
            partition_armcode=partition_armcode,
            partition_siren={i: self._client.is_siren_active(i) for i in indices},
            partition_dict={
                i: self._client.get_partition_status_dict(i) for i in indices
            },
            zones=self.platform_manager.sensor_state(),
            switch=self.platform_manager.switch_state(),
            device=self.platform_manager.device_state(),
        )
