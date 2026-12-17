"""Minimal Home Assistant stand-ins for loading panel_config modules that import Home Assistant.

Home Assistant is not installed for these tests. ``install()`` puts small fake modules into
``sys.modules`` for the names a module imports, plus a throwaway parent package (the
integration) with ``const`` and ``visonic_types``, and ``load()`` then loads a panel_config
module by file path under that package so its relative imports resolve. ``uninstall()``
restores ``sys.modules``.

Only what ``manager.py`` uses is provided. ``test_entities_static.py`` has its own stand-ins
for the entity side.
"""

from __future__ import annotations

import enum
import importlib.util
import pathlib
import sys
import types
from typing import Any

REPO = pathlib.Path(__file__).resolve().parents[2]
PANEL_CONFIG_DIR = REPO / "custom_components" / "visonic" / "panel_config"


class HomeAssistantError(Exception):
    """homeassistant.exceptions.HomeAssistantError"""


class AlarmControlPanelState(enum.StrEnum):
    DISARMED = "disarmed"
    ARMED_HOME = "armed_home"
    ARMED_AWAY = "armed_away"
    ARMING = "arming"
    PENDING = "pending"
    TRIGGERED = "triggered"


class AlarmPanelStatus(enum.IntEnum):
    """A copy of visonic_types.AlarmPanelStatus (that module imports Home Assistant)."""

    UNKNOWN = 1
    DISARMED = 2
    ARMING_HOME = 3
    ARMING_AWAY = 4
    ENTRY_DELAY = 5
    ARMED_HOME = 6
    ARMED_AWAY = 7
    ARMED_HOME_BYPASS = 8
    ARMED_AWAY_BYPASS = 9
    ARMED_HOME_INSTANT = 10
    ARMED_AWAY_INSTANT = 11
    ENTRY_DELAY_INSTANT = 12
    USER_TEST = 13
    DOWNLOADING = 14
    INSTALLER = 15


class DeviceType(enum.StrEnum):
    ETHERNET = "ethernet"
    SERIAL = "serial"
    CLOUD = "visonic_cloud_server"


class Later:
    """Stand-in for ``async_call_later``: records the calls; nothing fires on its own."""

    def __init__(self) -> None:
        self.pending: list[list[Any]] = []

    def __call__(self, hass: Any, delay: float, action: Any) -> Any:
        item = [delay, action]
        self.pending.append(item)

        def cancel() -> None:
            if item in self.pending:
                self.pending.remove(item)

        return cancel


class Stubs:
    """``with Stubs("_root") as stubs: module = stubs.load("manager")``"""

    def __init__(self, root: str) -> None:
        self.root = root
        self.later = Later()
        self._saved: dict[str, Any] = {}
        self._created: list[str] = []

    def _install(self, name: str, **attrs: Any) -> types.ModuleType:
        self._saved.setdefault(name, sys.modules.get(name))
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        self._created.append(name)
        return mod

    def _package(self, name: str, path: tuple[Any, ...] = ()) -> types.ModuleType:
        mod = self._install(name)
        mod.__path__ = [str(p) for p in path]
        return mod

    def __enter__(self) -> Stubs:
        self._package("homeassistant")
        self._package("homeassistant.components")
        self._package("homeassistant.components.alarm_control_panel")
        self._install(
            "homeassistant.components.alarm_control_panel.const", AlarmControlPanelState=AlarmControlPanelState
        )
        self._install("homeassistant.config_entries", ConfigEntry=object)
        self._install("homeassistant.const", CONF_HOST="host", CONF_PORT="port", CONF_TYPE="type")
        self._install("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
        self._install("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
        self._package("homeassistant.helpers")
        self._install("homeassistant.helpers.event", async_call_later=self.later)
        self._package(self.root)
        self._install(f"{self.root}.const", DOMAIN="visonic", PARTITION_ID_WHEN_BASE=-1, CONF_PANEL_CONFIG="panel_config")
        self._install(
            f"{self.root}.visonic_types", AlarmPanelStatus=AlarmPanelStatus, DeviceType=DeviceType
        )
        self._package(f"{self.root}.panel_config", (PANEL_CONFIG_DIR,))
        return self

    def load(self, module: str) -> types.ModuleType:
        name = f"{self.root}.panel_config.{module}"
        spec = importlib.util.spec_from_file_location(name, PANEL_CONFIG_DIR / f"{module}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        self._created.append(name)
        spec.loader.exec_module(mod)
        return mod

    def __exit__(self, *exc_info: Any) -> None:
        for name in [n for n in sys.modules if n.startswith(f"{self.root}.")]:
            sys.modules.pop(name, None)
        for name in self._created:
            sys.modules.pop(name, None)
        for name, old in self._saved.items():
            if old is not None:
                sys.modules[name] = old
