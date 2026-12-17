"""Provide Visonic diagnostics to Home Assistant System Health."""

from typing import Any

from homeassistant.components import system_health
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TYPE
from homeassistant.core import HomeAssistant, callback

from .const import CONF_PANEL_NUMBER, DOMAIN
from .visonic_data_types import VisonicPanelData
from .visonic_types import DeviceType


@callback
def async_register(
    hass: HomeAssistant, register: system_health.SystemHealthRegistration
) -> None:
    """Register System Health callbacks."""
    register.async_register_info(async_get_system_health)


def _format_status(value: bool | None) -> str:
    """Return a readable connection status."""
    if value is None:
        return "Unknown"
    return "Connected" if value else "Disconnected"


async def async_get_system_health(hass: HomeAssistant) -> dict[str, Any]:
    """Return connection information for each configured panel."""
    entries: list[ConfigEntry] = hass.config_entries.async_entries(DOMAIN)
    connection_types: list[str] = []
    cloud_api_status: list[str] = []
    panel_reporting_status: list[str] = []
    direct_connection_status: list[str] = []

    for index, entry in enumerate(entries, start=1):
        panel_data: VisonicPanelData | None = getattr(entry, "runtime_data", None)
        panel_id = (
            panel_data.panel_id
            if panel_data is not None
            else entry.data.get(CONF_PANEL_NUMBER, index)
        )
        try:
            connection_type = DeviceType(entry.data.get(CONF_TYPE, "unknown"))
            connection_name = {
                DeviceType.CLOUD: "Cloud",
                DeviceType.SERIAL: "Serial",
                DeviceType.ETHERNET: "Ethernet",
            }[connection_type]
        except ValueError:
            connection_type = None
            connection_name = "Unknown"

        connection_types.append(f"Panel {panel_id}: {connection_name}")

        if panel_data is None:
            if connection_type == DeviceType.CLOUD:
                cloud_api_status.append(f"Panel {panel_id}: Unknown")
                panel_reporting_status.append(f"Panel {panel_id}: Unknown")
            else:
                direct_connection_status.append(f"Panel {panel_id}: Unknown")
        elif connection_type == DeviceType.CLOUD:
            coordinator = panel_data.coordinator
            cloud_api_status.append(
                f"Panel {panel_id}: {_format_status(coordinator.cloud_api_connected)}"
            )
            panel_reporting_status.append(
                f"Panel {panel_id}: {_format_status(coordinator.panel_cloud_connected)}"
            )
        else:
            direct_connection_status.append(
                f"Panel {panel_id}: "
                f"{_format_status(panel_data.coordinator.is_connected())}"
            )

    return {
        "configured_panels": len(entries),
        "connection_types": "; ".join(connection_types)
        if connection_types
        else "None",
        "cloud_api_connection": "; ".join(cloud_api_status)
        if cloud_api_status
        else "None",
        "panel_reporting": "; ".join(panel_reporting_status)
        if panel_reporting_status
        else "None",
        "direct_panel_connection": "; ".join(direct_connection_status)
        if direct_connection_status
        else "None",
    }
