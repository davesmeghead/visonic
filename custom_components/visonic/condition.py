"""Provide Visonic motion automation conditions."""

from datetime import timedelta
from typing import Unpack, cast, override

import probatio

from homeassistant.components.event import (
    EventEntityStateAttribute,
)
from homeassistant.const import CONF_OPTIONS, CONF_TARGET, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.condition import (
    BEHAVIOR_ALL,
    BEHAVIOR_ANY,
    Condition,
    ConditionCheckParams,
    ConditionConfig,
)
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_referenced_entity_ids,
)
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .utils import filter_visonic_motion_entities

_MOTION_WINDOW_CONDITION_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_TARGET): cv.TARGET_FIELDS,
        probatio.Required(CONF_OPTIONS, default={}): {
            probatio.Required("behavior", default=BEHAVIOR_ANY): probatio.In(
                [BEHAVIOR_ANY, BEHAVIOR_ALL]
            ),
            probatio.Required("duration"): cv.positive_time_period,
        },
    }
)


class MotionWindowCondition(Condition):
    """Check whether selected motion events fall within a time window."""

    def __init__(
        self, hass: HomeAssistant, config: ConditionConfig, *, negate: bool
    ) -> None:
        """Initialize the condition."""
        super().__init__(hass, config)
        if config.target is None or config.options is None:
            raise ValueError("A target and duration are required")
        self._target = TargetSelection(config.target)
        self._behavior: str = config.options["behavior"]
        self._duration: timedelta = config.options["duration"]
        self._negate = negate

    @classmethod
    @override
    async def async_validate_config(
        cls, hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        """Validate condition configuration."""
        return cast(ConfigType, _MOTION_WINDOW_CONDITION_SCHEMA(config))

    @override
    def _async_check(self, **kwargs: Unpack[ConditionCheckParams]) -> bool:
        """Check the last event timestamp for the selected motion entities."""
        selected = async_extract_referenced_entity_ids(self._hass, self._target)
        entity_ids = filter_visonic_motion_entities(
            self._hass, selected.referenced | selected.indirectly_referenced
        )
        if not entity_ids:
            return False

        now = dt_util.utcnow()
        recent: list[bool] = []
        for entity_id in entity_ids:
            state = self._hass.states.get(entity_id)
            if state is not None and state.state == STATE_UNAVAILABLE:
                recent.append(False)
                continue
            event_time = (
                dt_util.parse_datetime(state.state)
                if state is not None
                and state.attributes.get(EventEntityStateAttribute.EVENT_TYPE)
                == "triggered"
                else None
            )
            is_recent = (
                event_time is not None
                and timedelta(0) <= now - event_time <= self._duration
            )
            recent.append(not is_recent if self._negate else is_recent)

        return (
            any(recent) if self._behavior == BEHAVIOR_ANY else all(recent)
        )


class MotionDetectedWithinCondition(MotionWindowCondition):
    """Check whether motion was detected within the selected duration."""

    def __init__(self, hass: HomeAssistant, config: ConditionConfig) -> None:
        """Initialize the condition."""
        super().__init__(hass, config, negate=False)


class MotionNotDetectedWithinCondition(MotionWindowCondition):
    """Check whether motion was not detected within the selected duration."""

    def __init__(self, hass: HomeAssistant, config: ConditionConfig) -> None:
        """Initialize the condition."""
        super().__init__(hass, config, negate=True)


CONDITIONS: dict[str, type[Condition]] = {
    "is_detected_within": MotionDetectedWithinCondition,
    "is_not_detected_within": MotionNotDetectedWithinCondition,
}


async def async_get_conditions(hass: HomeAssistant) -> dict[str, type[Condition]]:
    """Return the conditions for Visonic."""
    return CONDITIONS
