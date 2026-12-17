"""Provide Visonic motion automation triggers."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import cast, override

import probatio

from homeassistant.components.event import EventEntityStateAttribute
from homeassistant.const import CONF_OPTIONS, STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.target import (
    TargetSelection,
    TargetStateChangedData,
    async_extract_referenced_entity_ids,
    async_track_target_selector_state_change_event,
)
from homeassistant.helpers.trigger import (
    ENTITY_STATE_TRIGGER_SCHEMA,
    NotTriggeredReasonReporter,
    StatelessEntityTriggerBase,
    Trigger,
    TriggerActionRunner,
    TriggerConfig,
    TriggerNotTriggeredReporter,
)
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .utils import MOTION_DOMAIN_SPECS, filter_visonic_motion_entities

_NO_MOTION_TRIGGER_SCHEMA = ENTITY_STATE_TRIGGER_SCHEMA.extend(
    {
        probatio.Required(CONF_OPTIONS): {
            probatio.Required("duration"): cv.positive_time_period,
        }
    }
)
_MOTION_ACTIVE_FOR_TRIGGER_SCHEMA = ENTITY_STATE_TRIGGER_SCHEMA.extend(
    {
        probatio.Required(CONF_OPTIONS): {
            probatio.Required("duration"): cv.positive_time_period,
        }
    }
)


class MotionDetectedTrigger(StatelessEntityTriggerBase):
    """Trigger when a Visonic motion Event entity reports motion."""

    _domain_specs = MOTION_DOMAIN_SPECS

    @override
    def entity_filter(self, entities: set[str]) -> set[str]:
        """Keep only Visonic motion Event entities."""
        return filter_visonic_motion_entities(self._hass, entities)

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Initialize the trigger."""
        super().__init__(hass, config)
        self._observing_since = dt_util.utcnow()

    @override
    async def async_attach_runner(
        self,
        run_action: TriggerActionRunner,
        did_not_trigger: TriggerNotTriggeredReporter | None = None,
    ) -> CALLBACK_TYPE:
        """Listen for motion events that occur after this trigger starts."""
        self._observing_since = dt_util.utcnow()
        return await super().async_attach_runner(run_action, did_not_trigger)

    @override
    def is_valid_state(
        self,
        state: State,
        report_not_triggered: NotTriggeredReasonReporter,
    ) -> bool:
        """Match Visonic's motion event type."""
        event_time = dt_util.parse_datetime(state.state)
        return (
            state.attributes.get(EventEntityStateAttribute.EVENT_TYPE) == "triggered"
            and event_time is not None
            and event_time >= self._observing_since
        )


class NoMotionForTrigger(Trigger):
    """Trigger after selected motion entities have been quiet for a duration."""

    @classmethod
    @override
    async def async_validate_config(
        cls, hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        """Validate trigger configuration."""
        return cast(ConfigType, _NO_MOTION_TRIGGER_SCHEMA(config))

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Initialize the trigger."""
        super().__init__(hass, config)
        if config.target is None or config.options is None:
            raise ValueError("A target and duration are required")
        self._target = config.target
        self._duration: timedelta = config.options["duration"]

    @override
    async def async_attach_runner(
        self,
        run_action: TriggerActionRunner,
        did_not_trigger: TriggerNotTriggeredReporter | None = None,
    ) -> CALLBACK_TYPE:
        """Start the inactivity timer after the first observed motion event."""
        observing_since = dt_util.utcnow()
        last_motion: datetime | None = None
        last_event_times: dict[str, datetime] = {}
        unavailable_entities: set[str] = set()
        last_entity_id: str | None = None
        last_context = None
        timer_cancel: CALLBACK_TYPE | None = None
        timer_generation = 0

        @callback
        def handle_target_update(
            added: set[str],
            removed: set[str],
            entity_states: Mapping[str, State | None],
        ) -> None:
            nonlocal timer_cancel, timer_generation
            unavailable_entities.difference_update(removed)
            unavailable_entities.update(
                entity_id
                for entity_id in added
                if entity_states[entity_id] is None
                or entity_states[entity_id].state == STATE_UNAVAILABLE
            )
            if unavailable_entities and timer_cancel is not None:
                timer_cancel()
                timer_cancel = None
                timer_generation += 1

        @callback
        def state_changed(target_change: TargetStateChangedData) -> None:
            nonlocal last_motion, last_entity_id, last_context
            nonlocal timer_cancel, timer_generation

            event = target_change.state_change_event
            entity_id = event.data["entity_id"]
            state = event.data["new_state"]
            if state is None or state.state == STATE_UNAVAILABLE:
                unavailable_entities.add(entity_id)
                if timer_cancel is not None:
                    timer_cancel()
                    timer_cancel = None
                    timer_generation += 1
                return
            if entity_id in unavailable_entities:
                unavailable_entities.discard(entity_id)
                if event_time := dt_util.parse_datetime(state.state):
                    last_event_times[entity_id] = event_time
                return
            if state.attributes.get(EventEntityStateAttribute.EVENT_TYPE) != "triggered":
                return
            if (event_time := dt_util.parse_datetime(state.state)) is None:
                return
            previous_event_time = last_event_times.get(entity_id)
            if event_time < observing_since or (
                previous_event_time is not None and event_time <= previous_event_time
            ):
                return

            if timer_cancel is not None:
                timer_cancel()
            timer_generation += 1
            generation = timer_generation
            last_event_times[entity_id] = event_time
            last_motion = dt_util.utcnow()
            last_entity_id = entity_id
            last_context = event.context
            if unavailable_entities:
                return

            @callback
            def fire_if_still_quiet(_now: datetime) -> None:
                nonlocal timer_cancel
                if generation != timer_generation:
                    return
                timer_cancel = None
                if last_entity_id is None or unavailable_entities:
                    return
                run_action(
                    {"entity_id": last_entity_id, "duration": self._duration},
                    f"No motion for {self._duration}",
                    last_context,
                )

            remaining = self._duration - (dt_util.utcnow() - last_motion)
            timer_cancel = async_call_later(
                self._hass, max(0, remaining.total_seconds()), fire_if_still_quiet
            )

        unsubscribe = await async_track_target_selector_state_change_event(
            self._hass,
            self._target,
            state_changed,
            lambda entities: filter_visonic_motion_entities(self._hass, entities),
            handle_target_update,
        )

        @callback
        def async_remove() -> None:
            """Stop listening and cancel any pending inactivity timer."""
            nonlocal timer_cancel
            unsubscribe()
            if timer_cancel is not None:
                timer_cancel()
                timer_cancel = None

        return async_remove


class MotionActiveForTrigger(Trigger):
    """Trigger at the start and end of a fixed motion window."""

    @classmethod
    @override
    async def async_validate_config(
        cls, hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        """Validate trigger configuration."""
        validated = cast(ConfigType, _MOTION_ACTIVE_FOR_TRIGGER_SCHEMA(config))
        selection = async_extract_referenced_entity_ids(
            hass, TargetSelection(validated["target"])
        )
        selected_entities = filter_visonic_motion_entities(
            hass, selection.referenced | selection.indirectly_referenced
        )
        if len(selected_entities) != 1:
            raise probatio.Invalid(
                "Select exactly one Visonic motion Event entity"
            )
        return validated

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Initialize the trigger."""
        super().__init__(hass, config)
        if config.target is None or config.options is None:
            raise ValueError("A target and duration are required")
        self._target = config.target
        self._duration: timedelta = config.options["duration"]

    @override
    async def async_attach_runner(
        self,
        run_action: TriggerActionRunner,
        did_not_trigger: TriggerNotTriggeredReporter | None = None,
    ) -> CALLBACK_TYPE:
        """Fire at motion and after its fixed window, ignoring repeats in between."""
        observing_since = dt_util.utcnow()
        last_event_times: dict[str, datetime] = {}
        timer_cancel: CALLBACK_TYPE | None = None
        last_entity_id: str | None = None
        last_context = None

        @callback
        def state_changed(target_change: TargetStateChangedData) -> None:
            nonlocal timer_cancel, last_entity_id, last_context

            if timer_cancel is not None:
                return

            event = target_change.state_change_event
            entity_id = event.data["entity_id"]
            state = event.data["new_state"]
            if (
                state is None
                or state.state in (STATE_UNAVAILABLE, "unknown")
                or state.attributes.get(EventEntityStateAttribute.EVENT_TYPE)
                != "triggered"
            ):
                return
            event_time = dt_util.parse_datetime(state.state)
            previous_event_time = last_event_times.get(entity_id)
            if event_time is None or event_time < observing_since or (
                previous_event_time is not None and event_time <= previous_event_time
            ):
                return

            last_event_times[entity_id] = event_time
            last_entity_id = entity_id
            last_context = event.context

            @callback
            def fire_window_ended(_now: datetime) -> None:
                nonlocal timer_cancel
                timer_cancel = None
                if last_entity_id is None:
                    return
                run_action(
                    {
                        "entity_id": last_entity_id,
                        "duration": self._duration,
                        "active": False,
                    },
                    f"Motion window ended after {self._duration}",
                    last_context,
                )

            timer_cancel = async_call_later(
                self._hass, self._duration.total_seconds(), fire_window_ended
            )
            run_action(
                {
                    "entity_id": entity_id,
                    "duration": self._duration,
                    "active": True,
                },
                f"Motion window started for {self._duration}",
                event.context,
            )

        unsubscribe = await async_track_target_selector_state_change_event(
            self._hass,
            self._target,
            state_changed,
            lambda entities: filter_visonic_motion_entities(self._hass, entities),
        )

        @callback
        def async_remove() -> None:
            """Stop listening and cancel the pending fixed timer."""
            nonlocal timer_cancel
            unsubscribe()
            if timer_cancel is not None:
                timer_cancel()
                timer_cancel = None

        return async_remove


TRIGGERS: dict[str, type[Trigger]] = {
    "detected": MotionDetectedTrigger,
    "no_motion_for": NoMotionForTrigger,
    "motion_active_for": MotionActiveForTrigger,
}


async def async_get_triggers(hass: HomeAssistant) -> dict[str, type[Trigger]]:
    """Return the triggers for Visonic."""
    return TRIGGERS
