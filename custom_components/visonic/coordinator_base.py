"""Coordinator Base/Common class.

This class contains abstract methods that the coordinator in "cloud" and "direct" must implement
"""

from abc import abstractmethod
import asyncio
from collections.abc import Generator
import contextlib
import copy
from copy import deepcopy
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.alarm_control_panel.const import AlarmControlPanelState
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CODE, ATTR_ENTITY_ID, CONF_COMMAND, Platform
from homeassistant.core import (
    Callable,
    HomeAssistant,
    ServiceCall,
    State,
    callback,
    valid_entity_id,
)
from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    Debouncer,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import slugify

from .const import (
    ATTR_BYPASS,
    ATTR_DURATION,
    CONF_EMULATION_MODE,
    CONF_ENABLE_SENSOR_BYPASS,
    CONF_SWITCH_COMMAND,
    CONNECTION_STATUS_ATTRIBUTES,
    DEVICE_ATTRIBUTE_NAME,
    DOMAIN,
    PANEL_ATTRIBUTE_NAME,
    PARTITION_ID_WHEN_BASE,
    PE_PARTITION,
    PIN_REGEX,
    TEXT_LAST_EVENT_NAME,
    VISONIC_PANEL,
)
from .exceptions import VisonicException
from .image_manager import ImageManager
from .log_events import logEvents
from .platform_manager import PlatformManager
from .utils import (
    capitalize,
    getAlarmPanelUniqueIdent,
    parse_int_list,
    print_partition,
    to_bool,
)
from .visonic_data_types import VisonicCoordinatorData
from .visonic_types import (
    PANEL_TO_HA_STATUS_MAP,
    AlarmCommandStatus,
    AlarmPanelCommand,
    AlarmPanelStatus,
    AlarmSwitchCommand,
    AvailableNotifications,
    CommandResult,
    EmulationMode,
    PanelCondition,
    PanelStateData,
    TriggerAlarmType,
)

# ARM commands
ARM_COMMANDS = {
    AlarmPanelCommand.ARM_HOME,
    AlarmPanelCommand.ARM_AWAY,
    AlarmPanelCommand.ARM_HOME_INSTANT,
    AlarmPanelCommand.ARM_AWAY_INSTANT,
    AlarmPanelCommand.ARM_HOME_BYPASS,
    AlarmPanelCommand.ARM_AWAY_BYPASS,
}

MESSAGE_REASON_DICT = {
    AlarmCommandStatus.SUCCESS: "Success, sent Command to Panel",
    AlarmCommandStatus.FAIL_DOWNLOAD_IN_PROGRESS: "Failed to Send Command To Panel, not supported when downloading EPROM",
    AlarmCommandStatus.FAIL_INVALID_CODE: "Failed to Send Command To Panel, not allowed without valid pin",
    AlarmCommandStatus.FAIL_USER_CONFIG_PREVENTED: "Failed to Send Command To Panel, disabled by user settings",
    AlarmCommandStatus.FAIL_INVALID_STATE: "Failed to Send Command To Panel, invalid state requested",
    AlarmCommandStatus.FAIL_INVALID_RETURN: "Failed to Send Command To Panel, invalid state returned",
    AlarmCommandStatus.FAIL_INVALID_PROCESS_TOKEN: "Failed to Send Command To Panel, invalid process token from cloud server",
    AlarmCommandStatus.FAIL_SWITCH_PROBLEM: "Failed to Send Command To Panel, general Switch Problem",
    AlarmCommandStatus.FAIL_PANEL_CONFIG_PREVENTED: "Failed to Send Command To Panel, disabled by panel settings",
    AlarmCommandStatus.FAIL_ENTITY_INCORRECT: "Failed to Send Command To Panel, entity not supported",
    AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION: "Failed to Send Command To Panel, no connection to panel",
    AlarmCommandStatus.FAIL_ABSTRACT_CLASS_NOT_IMPLEMENTED: "Failed to Send Command To Panel, report error to integration author and send a log file",
}

_COORDINATOR_LOGGER = logging.getLogger(f"{__package__}.coordinator")
_COORDINATOR_LOGGER.setLevel(logging.CRITICAL)   # setting this enables the timing debug output from the HA coordinator
_MISSING = object()

###################################################################################
##############  Common coordinator for direct and cloud connections ###############
###################################################################################

class VisonicCoordinator(DataUpdateCoordinator[VisonicCoordinatorData]):
    """Abstract base class for coordinator, including common functions."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, panel_id: int,
                 lo: logEvents, update_interval: int, always_update: bool,
    ):
        """Initialize the Home Assistant base coordinator."""
        from .alarm_control_panel import VisonicAlarm  # noqa: PLC0415
        from .sensor import VisonicAlarmSensor  # noqa: PLC0415

        request_refresh_debouncer = Debouncer(
            hass,
            logger=_COORDINATOR_LOGGER,
            cooldown=update_interval,
            immediate=True,
        )
        super().__init__(
            hass,
            logger=_COORDINATOR_LOGGER,
            name=f"{capitalize(DOMAIN)} {entry.title}",
            config_entry=entry,
            update_interval=timedelta(seconds=update_interval),
            update_method=self.my_update_data,
            request_refresh_debouncer=request_refresh_debouncer,   # The function gets added inside
            #always_update=always_update,
        )

        self.panel_id = panel_id
        # do not use self.logger as it is defined in parent coordinator class
        self._event_logger = lo
        self._prev_panel_connected = False
        self.cloud_api_connected: bool | None = None
        self.panel_cloud_connected: bool | None = None
        self._coordinator_update_timer: Callable[[], None] | None = None
        self._stopping = False
        self._refresh_tasks: set[asyncio.Task[Any]] = set()
        self._command_lock = asyncio.Lock()
        self._last_my_state = None

        # This is the alarm control entity that is first created.
        #      For multi partiton panels, this is changed to be the overall control entity.
        #      For Basic Emulation Mode this is the sensor, otherwise it's the alarm_control_panel
        #   There is not a type definition due to circular imports
        self.alarm_entity: list[VisonicAlarmSensor | VisonicAlarm | None] = [None, None] #  VisonicAlarmSensor | VisonicAlarm | None

        # Declare image_manager and platform_manager using the base class so they can be used in this and derived classes
        self.image_manager: ImageManager = ImageManager(
            hass=self.hass,
            panelident=panel_id,
            entry=entry,
            logger=lo,
        )
        # Callback needed as this is a panel driven system
        #    All changes come bottom up
        self.platform_manager: PlatformManager = PlatformManager(
            hass=self.hass,
            panelident=panel_id,
            entry=entry,
            logger=lo,
            image_manager=self.image_manager,
        )

    @property
    def disable_all_panel_commands(self) -> bool:  # noqa: D102
        v = EmulationMode(self.config_entry.data.get(CONF_EMULATION_MODE, EmulationMode.POWERLINK))
        return v == EmulationMode.MINIMAL

    @property
    def force_standard_mode(self) -> bool:  # noqa: D102
        # If disable all commands then force standard is set to True
        if self.disable_all_panel_commands:
            return True
        v = EmulationMode(self.config_entry.data.get(CONF_EMULATION_MODE, EmulationMode.POWERLINK))
        return v == EmulationMode.STANDARD

    @property
    def log(self) -> logEvents:
        """Allow joined classes to log to the event log for diagnostics. Use it wisely."""
        return self._event_logger

    def start_coordinator_update_timer(self, delay: float) -> None:
        """Update timer for sequential update control."""
        if self._stopping:
            return
        if self._coordinator_update_timer is not None:
            #self.log.logstate_debug("coordinator update timer - cancelled old timer")
            self._coordinator_update_timer()
            self._coordinator_update_timer = None
        if delay <= 0.0:
            #self.log.logstate_debug("coordinator update timer - create task straight away, no delay")
            task = self.hass.async_create_task(self.async_state_changed_callback())
            self._refresh_tasks.add(task)
            task.add_done_callback(self._refresh_tasks.discard)
            return
        #self.log.logstate_debug(f"coordinator update timer {delay=}")
        self._coordinator_update_timer = async_call_later(
            self.hass,
            delay,
            self._coordinator_update_timer_callback,
        )

    @callback
    def _coordinator_update_timer_callback(self, _now: datetime) -> None:
        self._coordinator_update_timer = None
        if self._stopping:
            return
        #self.log.logstate_debug("coordinator update timer - create task")
        task = self.hass.async_create_task(self.async_state_changed_callback())
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    @contextlib.contextmanager
    def _track_refresh(self) -> Generator[None]:
        """Track an active refresh so shutdown can cancel and await it."""
        if self._stopping:
            raise asyncio.CancelledError
        task = asyncio.current_task()
        if task is not None:
            self._refresh_tasks.add(task)
        try:
            yield
        finally:
            if task is not None:
                self._refresh_tasks.discard(task)

    async def async_prepare_shutdown(self) -> None:
        """Stop new work and cancel coordinator refreshes before unloading platforms."""
        if self._stopping:
            return
        self._stopping = True
        if self._coordinator_update_timer is not None:
            self._coordinator_update_timer()
            self._coordinator_update_timer = None
        await self.async_shutdown()
        current_task = asyncio.current_task()
        refresh_tasks = tuple(
            task for task in self._refresh_tasks if task is not current_task
        )
        for task in refresh_tasks:
            task.cancel()
        await asyncio.gather(*refresh_tasks, return_exceptions=True)

    async def async_state_changed_callback(self) -> None:
        """An async version of state_changed_callback."""
        with self._track_refresh():
            self.log.logstate_debug("doing async_state_changed_callback")
            data = await self.create_state_snapshot()
            if not self._stopping:
                self.async_set_updated_data(data)

    def state_changed_callback(self, delay: float = 0.2) -> None:
        """Client calls this when the panel data has changed."""
        # If a single message from the panel contains multiple updates (i.e to multiple sensors, switches etc)
        #   meaning that this function gets called multiple times in quick succession
        #   then we should delay the update until they've all be processed.
        #   This cuts down on the number of coordinator update calls to the listeners
        self.start_coordinator_update_timer(delay)

    async def my_update_data(self) -> VisonicCoordinatorData:
        """Override the parent function."""
        with self._track_refresh():
            return await self._my_update_data()

    async def _my_update_data(self) -> VisonicCoordinatorData:
        """Fetch coordinator data while the refresh task is tracked."""
        if self._coordinator_update_timer is not None:
            # If a timer is in progress to perform a data update then cancel it
            self.log.logstate_debug("start timer - cancelled timer as doing update_data")
            self._coordinator_update_timer()
            self._coordinator_update_timer = None
        with contextlib.suppress(Exception):
            self._service_image_queue()
        _state_snapshot = None
        try:
            _state_snapshot = await self.create_state_snapshot()
        except UpdateFailed:
            raise
        except TimeoutError as err:
            raise UpdateFailedUnreachable(
                "Timed out while updating panel data"
            ) from err
        except Exception as err:
            raise UpdateFailed(str(err)) from err
        else:
            return _state_snapshot

    @abstractmethod
    async def create_state_snapshot(self) -> VisonicCoordinatorData:
        """Get the state snapshot."""

    @abstractmethod
    def hasStarted(self) -> bool:
        """Has the system started?"""

    @abstractmethod
    def ive_been_created(self):
        """Called when certain entities are first initialised to make sure they get the latest data."""

    @abstractmethod
    async def get_diagnostic_data(self) -> dict[str, Any]:
        """Build and return the diagnostics data for this panel."""

    def set_partition_name(
        self, partition: int | None = None, panel_entity_name: str | None = None
    ):
        """Set the partition naming for the alarm panel entities, this is for logging and reporting purposes."""
        self._event_logger.set_partition_name(partition, panel_entity_name)

    @abstractmethod
    async def async_panel_connect(self) -> bool:
        """Make the client connection to the panel."""

    @abstractmethod
    async def async_service_panel_reconnect(self, call: ServiceCall | None):
        """Service call to re-connect the comms connection."""

    @abstractmethod
    async def async_panel_stop(self):
        """Redirector to stop and unload the hub."""

    # the return value indicates whether any sensors needed to be bypassed
    @abstractmethod
    async def send_command(
        self,
        entity_id: str,
        command: AlarmPanelCommand,
        code: str | None,
        partition_set: set[int] | None,
    ) -> CommandResult:
        """Common send command function."""

    @abstractmethod
    async def send_bypass(
        self,
        entity_id: str,
        devid: int,
        bypass: bool,
        code: str | None,
    ) -> CommandResult:
        """Send bypass command."""

    @abstractmethod
    async def send_switch(self, entity_id: str, devid: int, command: AlarmSwitchCommand) -> CommandResult:
        """Set the Switch/PGM switch."""

    @abstractmethod
    def get_panel_pin_code(self, code: str | None):
        """Get code code."""

    @abstractmethod
    async def send_get_event_log(
        self, isValidPL: bool, code: str | None
    ) -> CommandResult:
        """Send get event log."""

    @abstractmethod
    async def send_command_sensor_image(self, devid: int | None, eid: str | None, duration: int) -> AlarmCommandStatus:
        """Abstract to implement send the command to the panel to get a camera image/video."""

    async def get_cached_image(self, sensor_id: int) -> bytearray | None:
        """Get the cached image."""
        if self.image_manager and hasattr(self.image_manager, "async_get_jpg_image"):
            return await self.image_manager.async_get_jpg_image(sensor_id)
        if self.image_manager and hasattr(self.image_manager, "get_jpg_image"):
            # run blocking sync code in executor
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self.image_manager.get_jpg_image, sensor_id
            )
        return None

    def process_command_result(self, cr: CommandResult | None):
        """Process the alarm command result and if not Success take appropriate action."""
        # This is generic across Direct and Cloud connections
        if cr is None:
            return
        acs_message = ""
        match (cr.status):
            case AlarmCommandStatus.SUCCESS:
                return
            case AlarmCommandStatus.FAIL_INVALID_CODE:
                acs_message = "invalid user code."
            case AlarmCommandStatus.FAIL_USER_CONFIG_PREVENTED:
                acs_message = "user configuration prevented."
            case AlarmCommandStatus.FAIL_SWITCH_PROBLEM:
                acs_message = "switch problem."
            case AlarmCommandStatus.FAIL_PANEL_CONFIG_PREVENTED:
                acs_message = "panel configuration prevented."
            case AlarmCommandStatus.FAIL_ABSTRACT_CLASS_NOT_IMPLEMENTED:
                acs_message = "internal error."
            case AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION:
                acs_message = "no panel connection."
            case AlarmCommandStatus.FAIL_DOWNLOAD_IN_PROGRESS:
                acs_message = "eeprom download in progress."
            case AlarmCommandStatus.FAIL_INVALID_STATE:
                acs_message = "invalid panel state."
            case AlarmCommandStatus.FAIL_INVALID_RETURN:
                acs_message = "invalid return."
            case AlarmCommandStatus.FAIL_ENTITY_INCORRECT:
                acs_message = "invalid or unknown sensor."
            case AlarmCommandStatus.FAIL_INVALID_PROCESS_TOKEN:
                acs_message = "cloud connection problem."

        if cr.panel is not None and cr.panel is not PanelCondition.NO_PANEL_CONDITION_DEFINED:
            full_message = f"{VISONIC_PANEL} {self.panel_id} - {cr.message}. " + MESSAGE_REASON_DICT[cr.status]
            datadict = self.platform_manager.populateSensorDictionary()
            datadict["command"] = cr.notify.title()
            datadict["reason"] = int(cr.status)
            datadict["reason_str"] = cr.status.name.replace("_", " ").title()
            datadict["message"] = full_message
            if cr.partitions is not None:
                datadict[PE_PARTITION] = cr.partitions
            self._event_logger.create_ha_fire_event(cr.panel, datadict, cr.eid)
            if cr.status != AlarmCommandStatus.SUCCESS:
                self._event_logger.create_ha_notification(
                    cr.notify,
                    full_message,
                )
        elif cr.eid is None:
            if cr.status != AlarmCommandStatus.SUCCESS:
                self._event_logger.create_ha_notification(
                    cr.notify,
                    f"{VISONIC_PANEL} {self.panel_id} - {cr.message}, failed, {acs_message}",
                )
        elif cr.status != AlarmCommandStatus.SUCCESS:
            self._event_logger.create_ha_notification(
                cr.notify,
                f"{VISONIC_PANEL} {self.panel_id} - {cr.message}, entity {cr.eid} failed, {acs_message}",
            )

    async def send_get_sensor_image(self, devid: int | None, eid: str | None, duration: int):
        """Send the command to the panel to get a camera image/video, after a few basic checks."""
        if self._stopping:
            return
        cr = CommandResult(
            status=AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
            notify=AvailableNotifications.IMAGE,
            message="Attempt to retrieve sensor image for panel",
            panel=PanelCondition.COMMAND_REJECTED,
            eid=eid,
        )
        if eid is None:
            self.process_command_result(cr)
            return
        if devid is None or devid < 0 or devid > 64:
            cr.eid = eid
            self.process_command_result(cr)
            return
        self.image_manager.mark_image_request(devid, duration)
        cr.status = await self.send_command_sensor_image(devid, eid, duration)
        cr.eid = eid
        self.async_update_listeners()
        self.process_command_result(cr)
        return

    def _service_image_queue(self) -> None:
        """On (re)connect drop stale image state; while idle and connected, dispatch the next queued request."""
        if self._stopping:
            return
        connected = self.is_connected()
        if connected and not self._prev_panel_connected:
            self.image_manager.reset_image_state()
        self._prev_panel_connected = connected
        if connected and not self.image_download_active():
            nxt = self.image_manager.pop_image_request()
            if nxt is not None:
                # mark active now so a re-poll before the send task runs can't dispatch a second request
                self.image_manager.mark_image_request(nxt[0], nxt[2])
                self.hass.async_create_task(self.send_get_sensor_image(nxt[0], nxt[1], nxt[2]))

    def image_download_active(self) -> bool:
        """Check if the image download process is active."""
        return self.image_manager.image_download_active()

    def image_download_data(self) -> dict[str, Any]:
        """Return the image download data."""
        if self.image_download_active():
            zone = self.image_manager.image_download_sensor()
            return {
                "zone": zone,
                "camera": self.image_manager.camera_name(zone) if zone is not None else None,
                "queued": self.image_manager.image_queue_depth(),
            }
        return {
            "zone": None,
            "camera": None,
            "queued": None,
        }

    def is_connected(self) -> bool:
        """Do we have a connection to a panel."""
        vcd: VisonicCoordinatorData = self.data
        return vcd is not None and vcd.connected

    def is_power_master(self) -> bool:
        """Do we have a connection to a panel."""
        vcd: VisonicCoordinatorData = self.data
        return vcd is not None and vcd.ispowermaster

    def get_panel_and_partition_state(self, partition: int | None) -> PanelStateData:
        """Update the state of the entity based on device data. This is common to Alarm and Sensor Entity."""

        vcd: VisonicCoordinatorData = self.data
        if not vcd:
            return PanelStateData()
        if not vcd.connected:
            return PanelStateData(
                attributes={
                    key: value
                    for key, value in vcd.statusdict.items()
                    if key not in CONNECTION_STATUS_ATTRIBUTES
                }
            )

        #_armcode = AlarmPanelStatus.UNKNOWN
        #_mystate = AlarmControlPanelState.DISARMED

        if partition == PARTITION_ID_WHEN_BASE and (
            vcd.panelstate is None or vcd.panelstate.partition is None
        ):
            # Check to make sure we have partitions, if not then set partition to None
            partition = None

        if partition is None:
            # A panel with no partitions and the siren data is for a single panel
            isa, dev, alarm = vcd.partition_siren.get(0, (False, 0, TriggerAlarmType.NONE))
            _armcode = vcd.partition_armcode.get(0, AlarmPanelStatus.UNKNOWN)
            stat: dict[str, Any] = deepcopy(
                vcd.panelstate.as_dict() if vcd.panelstate is not None else {}
            )
            stat |= vcd.partition_dict.get(0, {})
            stat.pop("partition", None)

        elif partition == PARTITION_ID_WHEN_BASE:
            # A panel with partitions and this is the base
            # Return the first tuple where the first element is True, or (False, 0) if none
            isa, dev, alarm = next(
                (t for t in vcd.partition_siren.values() if t[0]),
                (False, 0, TriggerAlarmType.NONE),
            )
            _armcode: AlarmPanelStatus = max(
                vcd.partition_armcode.values(), default=AlarmPanelStatus.UNKNOWN
            )
            stat: dict[str, Any] = deepcopy(vcd.panelstate.as_dict())
            if vcd.panelstate.partition is not None:
                # Update the partition numbers, list all partitions
                stat["partition"] = print_partition(vcd.panelstate.partition, 1)

        else:
            # A panel with partitions
            stat = vcd.partition_dict.get(partition, {})
            #stat["partition"] = {p+1 for p in stat["partition"]}
            isa, dev, alarm = vcd.partition_siren.get(
                partition, (False, 0, TriggerAlarmType.NONE)
            )
            _armcode = vcd.partition_armcode.get(partition, AlarmPanelStatus.UNKNOWN)
            # Update the partition number, only identify the current partition
            stat["partition"] = print_partition(partition, 1)

        if isa:
            _mystate = AlarmControlPanelState.TRIGGERED
        elif _armcode == AlarmPanelStatus.DOWNLOADING:
            _mystate = self._last_my_state
        elif _armcode in PANEL_TO_HA_STATUS_MAP:
            _mystate = PANEL_TO_HA_STATUS_MAP[_armcode]
        else:
            _mystate = None

        self._last_my_state = _mystate

        statusdict: dict[str, Any] = (
            {
                key: value
                for key, value in vcd.statusdict.items()
                if key not in CONNECTION_STATUS_ATTRIBUTES
            }
            if partition in (None, PARTITION_ID_WHEN_BASE)
            else {}
        )

        if "state" in stat and isinstance(stat["state"], AlarmPanelStatus):
            stat["state"] = stat["state"].name.lower()

        _dsa: dict[str, Any] = {
            **(stat or {}),
            **(statusdict or {}),
            PANEL_ATTRIBUTE_NAME: str(self.panel_id),
        }

        for k,v in _dsa.items():
            if v is None:
                _dsa[k] = "none"

        last_event: str | None = _dsa.get(TEXT_LAST_EVENT_NAME)
        _last_event_name: str | None = (
            last_event if last_event and len(last_event) > 2 else None
        )
        return PanelStateData(
            connected=vcd.connected,
            is_power_master=vcd.ispowermaster,
            achieved_powerlink=vcd.achieved_powerlink,
            trigger_device=(dev, alarm),
            alarm_state=_mystate,
            panel_state=_armcode,
            attributes=copy.deepcopy(_dsa),
            last_event_name=_last_event_name,
        )

    async def _command_bypass_on_open_zones(self, sl: list[int]) -> CommandResult | None:
        if sl:
            # There is at least one zone needs bypassing so check the user setting whether it's allowed
            esb = to_bool(self.config_entry.options.get(CONF_ENABLE_SENSOR_BYPASS))
            if not esb:
                return CommandResult(
                    AlarmCommandStatus.FAIL_USER_CONFIG_PREVENTED,
                    AvailableNotifications.COMMAND,
                    message="Sensor Bypass State",
                    panel=PanelCondition.CHECK_BYPASS_COMMAND,
                )
            for s in sl:
                self._event_logger.logstate_info(f"Attempting to bypass sensor: {s}")
                status = await self.send_bypass(None, s, True, None)
                if status.status != AlarmCommandStatus.SUCCESS:
                    return CommandResult(
                        status.status,
                        AvailableNotifications.BYPASS,
                        message="Failed bypass",
                    )
        return None

    async def bypass_open_zones(self, part: set[int] | None) -> CommandResult:
        """Obtain and then bypass any open contact sensor / wired zones."""
        sl = list(self.platform_manager.get_sensors_to_bypass(part))
        if len(sl) > 0:
            # There are open zones to bypass
            if (cr := await self._command_bypass_on_open_zones(sl)) is not None:
                # Bypass was not successful, return error status
                return cr
        return CommandResult(
            AlarmCommandStatus.SUCCESS,
            AvailableNotifications.COMMAND
        )

    async def check_the_basics(self, call: ServiceCall, message: str) -> bool:
        """Common checker to check if panel is connected and user permissions."""
        if not self._stopping and not self.disable_all_panel_commands:
            # Commands are enabled
            self._event_logger.logstate_debug(f"Received {message} request")
            if call.context.user_id:
                # self._event_logger.logstate_debug(f"Checking user information for permissions: {call.context.user_id}")
                # Check security permissions (that this user has access to the alarm panel entity)
                await self.checkUserPermission(
                    call,
                    POLICY_READ,
                    Platform.ALARM_CONTROL_PANEL
                    + "."
                    + slugify(getAlarmPanelUniqueIdent(self.panel_id)),
                )
            self._event_logger.logstate_debug(
                f"Received {message} request - user approved"
            )
            return True
        return False

    async def checkUserPermission(self, call: ServiceCall, perm: str, entity: str):
        """Check that the use has permission to do the action."""
        if not isinstance(call.context.user_id, str):
            raise UnknownUser(
                context=call.context,
                entity_id=entity,
                permission=perm,
            )
        user = await self.hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(
                context=call.context,
                entity_id=entity,
                permission=perm,
            )
        if not user.permissions.check_entity(entity, perm):
            raise Unauthorized(
                context=call.context,
                entity_id=entity,
                permission=perm,
            )

    def decode_code_from_call_data(
        self,
        call: ServiceCall,
        strict: bool = False,
    ) -> tuple[bool, str | None]:
        """Decode the alarm code from the call data."""
        code = call.data.get(ATTR_CODE)

        # If the code is defined then it must be a 4 digit string
        if code is not None:
            if isinstance(code, dict):
                code: str = code["code"]
            if isinstance(code, str):
                if len(code) == 0:
                    if strict:
                        return False, None
                    code = None
                elif not PIN_REGEX.match(code):
                    return False, None
            else:
                return False, None
        else:
            self._event_logger.logstate_debug("[decode_code_from_call_data] Decode code from call and it's None")
            return False, None

        if code and not PIN_REGEX.match(code):
            code = "0000"
        is_valid, pin_code = self.get_panel_pin_code(code=code)
        if is_valid:
            return True, pin_code
        return False, None

    async def _decode_entity(
        self,
        call: ServiceCall,
        ent_type: str,
        message: str,
        an: AvailableNotifications,
    ) -> tuple[int | None, str | None]:
        """Decode the entity from the call data using inline assignments."""

        def fail(msg: str) -> tuple[int | None, str | None]:
            return None, msg

        if ATTR_ENTITY_ID not in call.data:
            return fail("but entity not defined")

        eid: str | list[str] = call.data.get(ATTR_ENTITY_ID, "")

        if isinstance(eid, list):  # sometimes it is a list with 1 entry
            if not eid:
                return fail("but entity not defined")
            eid = eid[0]

        if len(eid) > 0:
            # Make sure it's a valid entity and that the user has permission for it, and that it is for this panel
            eid = eid if eid.startswith(f"{ent_type}.") else f"{ent_type}.{eid}"
            if not valid_entity_id(eid):
                return fail(f"invalid entity {eid}")
            if call.context.user_id:
                await self.checkUserPermission(call, POLICY_CONTROL, eid)
            if not (state := self.hass.states.get(eid)):
                return fail(f"unknown device state for entity {eid}")
            devid = state.attributes.get(DEVICE_ATTRIBUTE_NAME)
            panel = state.attributes.get(PANEL_ATTRIBUTE_NAME)
            if panel is None or devid is None:
                return fail(f"incorrect entity {eid}")
            if panel != self.panel_id:
                return fail(f"device {devid} but entity {eid} not connected to this panel")
            return devid, eid

        return fail(f"invalid entity type {eid}  {type(eid)}")

    async def async_service_panel_eventlog(self, call: ServiceCall) -> CommandResult:
        """Service call to retrieve the event log from the panel. This currently just gets dumped in the HA log file."""
        if not await self.check_the_basics(call, "event log"):
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.EVENTLOG,
                message="The basic checks failed",
                panel=PanelCondition.CHECK_EVENT_LOG_COMMAND,
            )
        is_valid, code = self.decode_code_from_call_data(call)
        if not is_valid:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_CODE,
                AvailableNotifications.EVENTLOG,
                message="Invalid Code",
                panel=PanelCondition.CHECK_EVENT_LOG_COMMAND,
            )
        return await self.send_get_event_log(code=code)

    async def async_service_panel_zoneinfo(self, call: ServiceCall) -> dict[str, Any]:
        """Service call get open zones in the panel."""
        valid = await self.check_the_basics(
            call, "panel zone info"
        )
        # Passing valid = False in returns an empty structure with the validity False
        return await self.platform_manager.async_get_zone_switch_info(valid)

    async def async_service_sensor_image(self, call: ServiceCall) -> CommandResult:
        """Service call to fetch camera images, for one camera or several."""
        if not await self.check_the_basics(call, "sensor image"):
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.BYPASS,
                message="The basic checks failed",
            )
        # _decode_entity only ever looks at the first entity, so walk the list and ask for each.
        # The requests queue in the coordinator and go out one at a time.
        entities = call.data.get(ATTR_ENTITY_ID) or []
        duration = call.data.get(ATTR_DURATION, 5)
        if not isinstance(entities, list):
            entities = [entities]
        for entity in entities:
            single = ServiceCall(
                call.hass, call.domain, call.service,
                {**call.data, ATTR_ENTITY_ID: entity}, call.context,
            )
            devid, eid = await self._decode_entity(
                single,
                Platform.IMAGE,
                "retrieve sensor image",
                AvailableNotifications.IMAGE,
            )
            if devid is None:  # This creates notifications so no need to do anything else
                return CommandResult(
                    AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
                    AvailableNotifications.IMAGE,
                    eid=eid,
                )
            await self.send_get_sensor_image(devid, eid, duration)
        return None

    async def async_service_sensor_bypass(self, call: ServiceCall) -> CommandResult:
        """Service call to bypass a sensor in the panel."""
        # These create notifications so no need to do anything else
        if not await self.check_the_basics(call, "sensor bypass"):
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.BYPASS,
                message="The basic checks failed",
            )
        devid, eid = await self._decode_entity(
            call,
            Platform.SELECT,
            "bypass a sensor",
            AvailableNotifications.BYPASS,
        )
        if devid is None:  # This creates notifications so no need to do anything else
            return CommandResult(
                AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
                AvailableNotifications.BYPASS,
                eid=eid,
            )
        is_valid, code = self.decode_code_from_call_data(call)
        if not is_valid:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_CODE,
                AvailableNotifications.BYPASS,
                message="Invalid Code",
                panel=PanelCondition.CHECK_BYPASS_COMMAND,
                eid=eid,
            )
        bypass: bool = call.data.get(ATTR_BYPASS, False)
        return await self.send_bypass(eid, devid, bypass, code)

    async def async_service_panel_command(self, call: ServiceCall) -> CommandResult:
        """Service call to send an arm/disarm command to the panel."""
        if not await self.check_the_basics(call, "command"):
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.COMMAND,
                message="The basic checks failed"
            )
        command_name: str | None = call.data.get(CONF_COMMAND, "")
        if not command_name:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.COMMAND,
                message="Command not set",
            )
        if not (eid := call.data.get(ATTR_ENTITY_ID)):
            return CommandResult(
                AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
                AvailableNotifications.COMMAND,
                message="Entity not set",
            )

        command: AlarmPanelCommand | None = AlarmPanelCommand.from_name(command_name)
        if command is None:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.COMMAND,
                message="Command not set",
                eid=eid,
            )

        # Get the code_format and code_arm_required from the alarm control panel entity
        state : State | None = self.hass.states.get(eid)
        if state is None:
            return CommandResult(
                AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
                AvailableNotifications.COMMAND,
                message="Entity state not available",
                panel=PanelCondition.CHECK_ARM_DISARM_COMMAND,
                eid=eid,
            )
        attributes: dict[str, Any] = state.attributes if state else {}
        code_format = attributes.get("code_format", _MISSING)
        code_arm_required = attributes.get("code_arm_required", _MISSING)
        if code_format is _MISSING or code_arm_required is _MISSING:
            # If the code format or code_arm_required is missing, we assume that the panel is disconnected
            return CommandResult(
                AlarmCommandStatus.FAIL_PANEL_NO_CONNECTION,
                AvailableNotifications.COMMAND,
                message="Entity state prevents command being executed, assume the panel is disconnected",
                panel=PanelCondition.CHECK_ARM_DISARM_COMMAND,
                eid=eid,
            )

        # If the code is required and we're trying to disarm or mute the siren
        condition1 = code_format is not None and command in (AlarmPanelCommand.DISARM, AlarmPanelCommand.MUTE)
        condition2 = code_arm_required and command not in (AlarmPanelCommand.DISARM, AlarmPanelCommand.MUTE)
        strict = condition1 or condition2

        is_valid, code = self.decode_code_from_call_data(call, strict = strict)

        self._event_logger.logstate_debug(f"[async_service_panel_command] {strict=}  {is_valid=}")

        if not is_valid:
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_CODE,
                AvailableNotifications.COMMAND,
                message="Invalid code for this command",
                panel=PanelCondition.CHECK_ARM_DISARM_COMMAND,
                eid=eid,
            )

        self._event_logger.logstate_debug(
            f"[service_panel_command]   Sending Command: {command.name}  from raw string: {command_name}"
        )
        partition = attributes.get("partition")
        partition_set = None   # all partitions
        if isinstance(partition, str) and len(partition) > 0:
            partition_list = parse_int_list(partition)
            partition_set = {a-1 for a in partition_list if a >= 1}

        return await self.send_command(
            eid, command, code, partition_set,
        )

    async def async_service_panel_switch(self, call: ServiceCall) -> CommandResult:
        """Service call to set an switch device in the panel."""
        # This creates notifications so no need to do anything else
        if not await self.check_the_basics(call, "switch command"):
            return CommandResult(
                AlarmCommandStatus.FAIL_INVALID_STATE,
                AvailableNotifications.SWITCH,
                message="The basic checks failed",
            )
        devid, eid = await self._decode_entity(
            call,
            Platform.SWITCH,
            "switch command",
            AvailableNotifications.SWITCH,
        )
        if devid is None:  # This creates notifications so no need to do anything else
            return CommandResult(
                AlarmCommandStatus.FAIL_ENTITY_INCORRECT,
                AvailableNotifications.SWITCH,
                message="Invalid Entity",
                eid=eid
            )

        command_name = call.data.get(CONF_SWITCH_COMMAND, "OFF")
        command: AlarmSwitchCommand | None = AlarmSwitchCommand.from_name(command_name)
        if command is not None:
            return await self.send_switch(eid, devid, command)

        return CommandResult(
            AlarmCommandStatus.FAIL_SWITCH_PROBLEM,
            AvailableNotifications.SWITCH,
            message="Invalid Command",
            eid=eid,
        )


    def alarm_and_sensor_common_setup(
        self, entry: ConfigEntry, alarm: bool, ref: int, piu: set[int] | None, identifier: str, show_keypad: bool
    ) -> list[Entity]:
        """Common function that takes in all parameters to setup either an Alarm Control Panel or a Sensor."""
        # I import these here otherwise there is a circular import.
        #    The alternative is to have this function repeated (almost) in VisonicAlarm and VisonicAlarmSensor
        #     and i'd rather it was in one place i.e. here
        from .alarm_control_panel import VisonicAlarm  # noqa: PLC0415
        from .sensor import VisonicAlarmSensor  # noqa: PLC0415

        if not 0 <= ref < len(self.alarm_entity):
            raise VisonicException("Alarm panel references are in error", code=300)

        entities: list[Entity] = []

        # There can be a panel with no partitions    where piu = None
        # If a panel has partitions then piu is a set. Partitions are 1,2,3 but we use 0,1,2
        # The problem is, on first connection we don't know of any partitions, we only know when in powerlink/std+ "later"
        # So on first connection create one Alarm or Sensor Entity and assume no partitions (as not many people would use them)
        # If there are partitions "later", then
        #     1) Convert the single Entity to "dumb"
        #              The entity attributes are a collation from all other partitions
        #              The partition set is {0,1,2} i.e all partitions.  Commands such as Arm/Disarm then command all partitions
        #     2) Add new Alarm or Sensor Entities, one per partition
        #
        #  e.g. A panel with 2 partitions will have 3 Alarm or Sensor Entities.
        if piu is None and self.alarm_entity[ref] is None:
            # No partitions and this is the first time the function has been called
            #   Make sure this is only done once, create the panel Entity
            self.alarm_entity[ref] = (
                VisonicAlarm(entry=entry, partition=None, identifier=identifier, show_keypad=show_keypad)
                if alarm
                else VisonicAlarmSensor(entry=entry, partition=None, identifier=identifier)
            )
            entities.append(self.alarm_entity[ref])
        elif piu is not None and len(piu) > 1:
            # Partitions
            if self.alarm_entity[ref] is None:
                # This should probably not happen i.e. partitions are known about straight away
                # Create the base/dumb panel first to command all partitions
                self.alarm_entity[ref] = (
                    VisonicAlarm(entry=entry, partition=None, identifier=identifier, show_keypad=show_keypad)
                    if alarm
                    else VisonicAlarmSensor(entry=entry, partition=None, identifier=identifier)
                )
                self.alarm_entity[ref].set_as_base_panel()
                entities.append(self.alarm_entity[ref])
            else:
                # base/dumb panel entity already created (above) so just modify it
                self.alarm_entity[ref].set_as_base_panel()
            # Create an entity for each partition
            entities.extend(
                [
                    (
                        VisonicAlarm(entry=entry, partition=p, identifier=identifier, show_keypad=show_keypad)
                        if alarm
                        else VisonicAlarmSensor(entry=entry, partition=p, identifier=identifier)
                    )
                    for p in piu
                ]
            )
        return entities
