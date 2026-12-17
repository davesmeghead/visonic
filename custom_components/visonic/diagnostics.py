"""Diagnostics support for Visonic Integration."""

import re
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_CODE,
    CONF_DEVICE,
    CONF_EMAIL,
    CONF_EXTERNAL_URL,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
)
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CLOUD_APP_ID,
    CONF_CLOUD_SESSION_TOKEN,
    CONF_CLOUD_UPLINK_AES_KEY,
    CONF_CLOUD_UPLINK_PANEL_ID,
    CONF_CLOUD_UPLINK_UPDATE_URL,
    CONF_CLOUD_USER_TOKEN,
    CONF_DOWNLOAD_CODE,
    CONF_PANEL_SERIAL,
)
from .coordinator_base import VisonicCoordinator
from .exceptions import VisonicException
from .visonic_data_types import VisonicPanelData

REDACT_ME = (
    CONF_CODE,
    CONF_CLOUD_APP_ID,
    CONF_CLOUD_SESSION_TOKEN,
    CONF_CLOUD_UPLINK_AES_KEY,
    CONF_CLOUD_UPLINK_PANEL_ID,
    CONF_CLOUD_UPLINK_UPDATE_URL,
    CONF_CLOUD_USER_TOKEN,
    CONF_DEVICE,
    CONF_DOWNLOAD_CODE,
    CONF_EMAIL,
    CONF_EXTERNAL_URL,
    CONF_HOST,
    CONF_PANEL_SERIAL,
    CONF_PASSWORD,
    CONF_PORT,
)

def redact_panel_identification(value: str, identification: str | None) -> str:
    """Obfuscate a known panel identifier, including embedded occurrences."""
    if not identification:
        return value
    return re.sub(re.escape(identification), "**REDACTED**", value, flags=re.IGNORECASE)

def _redact_identifiers(value: Any, identifiers: set[str]) -> Any:
    """Remove known panel identifiers from diagnostic strings and mappings."""
    if isinstance(value, str):
        for identifier in sorted(identifiers, key=len, reverse=True):
            value = redact_panel_identification(value, identifier)
        return value
    if isinstance(value, dict):
        return {
            _redact_identifiers(key, identifiers): _redact_identifiers(
                item, identifiers
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_identifiers(item, identifiers) for item in value]
    return value

async def async_get_config_entry_diagnostics(
    _hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics."""
    vcd: VisonicPanelData = entry.runtime_data
    coordinator: VisonicCoordinator = vcd.coordinator
    if coordinator is None:
        raise VisonicException("Diagnostics has been given invalid coordinator", 101)

    if not coordinator:
        diagnostics = {
            "integration connected": "no",
            "panel connected": "no",
        }
    else:
        diagdata = await coordinator.get_diagnostic_data()
        diagnostics = {"entry": entry.options, **diagdata}

    redacted = async_redact_data(diagnostics, REDACT_ME)
    identifiers = {
        identifier
        for identifier in (
            entry.data.get(CONF_PANEL_SERIAL),
            entry.options.get(CONF_CLOUD_UPLINK_PANEL_ID),
            getattr(coordinator, "panel_serial", None),
        )
        if isinstance(identifier, str) and identifier
    }
    return _redact_identifiers(redacted, identifiers)
