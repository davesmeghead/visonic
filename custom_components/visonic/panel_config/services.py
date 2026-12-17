"""The ``visonic.panel_config_*`` and ``visonic.panel_*_device`` actions.

Registered once per Home Assistant start from ``__init__.async_setup``, inside a guarded lazy
import, so a fault here can never stop the alarm integration from loading.

Every action takes the ``entity_id`` of the panel's alarm entity (any entity of the panel
works), is limited to administrators when a user calls it, and returns a response. A handler
only finds the panel's ``PanelConfigManager`` and calls it: the safety rules, the time limits
and the error texts all live in the manager.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

import probatio

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from ..const import DOMAIN  # noqa: TID252
from ..services import get_config_from_call, get_coordinator  # noqa: TID252

_LOGGER = logging.getLogger(__name__)

SERVICE_REFRESH = "panel_config_refresh"
SERVICE_GET = "panel_config_get"
SERVICE_SET = "panel_config_set"
SERVICE_DUMP = "panel_config_dump"
SERVICE_ENROL = "panel_enrol_device"
SERVICE_REMOVE = "panel_remove_device"

ATTR_SCOPE = "scope"
ATTR_KEY = "key"
ATTR_ZONE = "zone"
ATTR_VALUE = "value"
ATTR_ENROL_ID = "enrol_id"
ATTR_ZONE_TYPE = "zone_type"
ATTR_LOCATION = "location"
ATTR_CHIME = "chime"
ATTR_PARTITIONS = "partitions"
ATTR_KIND = "kind"
ATTR_NUMBER = "number"

SCOPES = ("enabled", "all-zone-settings")
KINDS = ("zone", "keyfob", "keypad", "siren", "pendant")

_ZONE = probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=64))
# a raw number, or the text of an option ("melody-chime", "Perimeter")
_NUMBER_OR_LABEL = probatio.Any(cv.positive_int, cv.string)

SCHEMA_REFRESH = probatio.Schema(
    {
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Optional(ATTR_SCOPE, default=SCOPES[0]): probatio.In(SCOPES),
    }
)
SCHEMA_GET = probatio.Schema(
    {
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Optional(ATTR_KEY): cv.string,
        probatio.Optional(ATTR_ZONE): _ZONE,
    }
)
SCHEMA_SET = probatio.Schema(
    {
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required(ATTR_KEY): cv.string,
        probatio.Required(ATTR_VALUE): _NUMBER_OR_LABEL,
        probatio.Optional(ATTR_ZONE): _ZONE,
    }
)
SCHEMA_DUMP = probatio.Schema({probatio.Required(ATTR_ENTITY_ID): cv.entity_id})
SCHEMA_ENROL = probatio.Schema(
    {
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required(ATTR_ENROL_ID): cv.string,
        probatio.Required(ATTR_ZONE): _ZONE,
        probatio.Optional(ATTR_ZONE_TYPE): _NUMBER_OR_LABEL,
        probatio.Optional(ATTR_LOCATION): _NUMBER_OR_LABEL,
        probatio.Optional(ATTR_CHIME): _NUMBER_OR_LABEL,
        probatio.Optional(ATTR_PARTITIONS): probatio.All(
            cv.ensure_list, [probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=3))]
        ),
    }
)
SCHEMA_REMOVE = probatio.Schema(
    {
        probatio.Required(ATTR_ENTITY_ID): cv.entity_id,
        probatio.Required(ATTR_KIND): probatio.In(KINDS),
        probatio.Required(ATTR_NUMBER): probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=64)),
    }
)


async def async_register_panel_config_services(hass: HomeAssistant) -> None:
    """Register the panel configuration actions (admin only, all with a response)."""

    def manager_for(call: ServiceCall, service: str) -> Any:
        """The manager of the panel the call's entity belongs to."""
        from .manager import async_get_manager  # noqa: PLC0415

        vcd_dict = get_config_from_call(hass, call, False, service)
        coordinator = get_coordinator(next(iter(vcd_dict.values()), None), service)
        return async_get_manager(hass, coordinator.config_entry)

    def handler(
        service: str, action: Callable[[Any, ServiceCall], Awaitable[dict[str, Any]]]
    ) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
        async def handle(call: ServiceCall) -> ServiceResponse:
            _LOGGER.info("Service %s called", service)
            try:
                return await action(manager_for(call, service), call)
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001
                # only the error type: an unexpected error's text is not vetted for display
                _LOGGER.warning("Service %s failed (%s)", service, type(err).__name__)
                raise HomeAssistantError(
                    f"Visonic service {service} failed ({type(err).__name__})"
                ) from None

        return handle

    async def refresh(manager: Any, call: ServiceCall) -> dict[str, Any]:
        return await manager.async_refresh(call.data[ATTR_SCOPE], requested=True)

    async def get(manager: Any, call: ServiceCall) -> dict[str, Any]:
        return await manager.async_get(call.data.get(ATTR_KEY), call.data.get(ATTR_ZONE))

    async def set_(manager: Any, call: ServiceCall) -> dict[str, Any]:
        return await manager.async_set(
            call.data[ATTR_KEY], call.data[ATTR_VALUE], call.data.get(ATTR_ZONE)
        )

    async def dump(manager: Any, _call: ServiceCall) -> dict[str, Any]:
        return await manager.async_dump()

    async def enrol(manager: Any, call: ServiceCall) -> dict[str, Any]:
        return await manager.async_enrol(
            call.data[ATTR_ENROL_ID],
            call.data[ATTR_ZONE],
            zone_type=call.data.get(ATTR_ZONE_TYPE),
            location=call.data.get(ATTR_LOCATION),
            chime=call.data.get(ATTR_CHIME),
            partitions=call.data.get(ATTR_PARTITIONS),
        )

    async def remove(manager: Any, call: ServiceCall) -> dict[str, Any]:
        return await manager.async_remove(call.data[ATTR_KIND], call.data[ATTR_NUMBER])

    for service, action, schema, response in (
        (SERVICE_REFRESH, refresh, SCHEMA_REFRESH, SupportsResponse.OPTIONAL),
        (SERVICE_GET, get, SCHEMA_GET, SupportsResponse.ONLY),
        (SERVICE_SET, set_, SCHEMA_SET, SupportsResponse.OPTIONAL),
        (SERVICE_DUMP, dump, SCHEMA_DUMP, SupportsResponse.ONLY),
        (SERVICE_ENROL, enrol, SCHEMA_ENROL, SupportsResponse.OPTIONAL),
        (SERVICE_REMOVE, remove, SCHEMA_REMOVE, SupportsResponse.OPTIONAL),
    ):
        async_register_admin_service(
            hass, DOMAIN, service, handler(service, action), schema, response
        )
