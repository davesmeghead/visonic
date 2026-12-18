"""Panel activity: where an event came from, and the event entity's types and attributes."""

from datetime import datetime

import pytest

from custom_components.visonic.const import (
    PE_EVENT,
    PE_EVENT_CODE,
    PE_NAME,
    PE_PARTITION,
    PE_SOURCE_CODE,
    PE_SOURCE_NUMBER,
    PE_SOURCE_TYPE,
    PE_TIME,
)
from custom_components.visonic.direct.language_decoder import LanguageDecoder
from custom_components.visonic.direct.panel_event_coordinator import (
    PanelEventCoordinator,
)
from custom_components.visonic.event import (
    PANEL_ACTIVITY_EVENT_TYPES,
    panel_activity_attributes,
    panel_activity_event_type,
)


class _Logger:
    def logstate_debug(self, *_a, **_k): ...
    def logstate_info(self, *_a, **_k): ...


@pytest.fixture
def decoder():
    return LanguageDecoder(hass=None)


@pytest.mark.parametrize(
    ("index", "expected"),
    [
        (0, ("system", None)),
        (1, ("zone", 1)),
        (64, ("zone", 64)),
        (65, ("fob", 1)),
        (67, ("fob", 3)),
        (97, ("user", 1)),
        (144, ("user", 48)),
        (145, ("pad", 1)),
        (205, ("powerlink", None)),
        (206, ("ptag", 1)),
        (238, ("repeater", 1)),
        (999, ("undefined", None)),
        (-1, ("undefined", None)),
        (None, ("undefined", None)),
    ],
)
def test_powermaster_sources(decoder, index, expected):
    assert decoder.get_source(True, index) == expected


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, ("system", None)), (31, ("fob", 1)), (39, ("user", 1)), (47, ("pad", 1)), (78, ("powerlink", None))],
)
def test_powermax_sources(decoder, index, expected):
    assert decoder.get_source(False, index) == expected


def test_source_agrees_with_the_name_for_every_index(decoder):
    """The type and number always match the name the integration already uses."""
    for is_pm, names in ((True, decoder.user_log_power_master), (False, decoder.user_log_power_max)):
        for index, name in enumerate(names):
            kind, number = decoder.get_source(is_pm, index)
            entry = next(v for v in decoder.device_types if v.key == kind) if kind != "undefined" else None
            if entry is not None:
                assert name.startswith(entry.name), (is_pm, index, name, kind)
            if number is not None:
                assert name == f"{entry.name} {number:>02}", (is_pm, index, name, kind, number)


def _convert(decoder, *, pm, source, event):
    coordinator = PanelEventCoordinator(
        hass=None, entry=None, callbackSender=None, language_decoder=decoder, logger=_Logger(), ispm=pm
    )
    coordinator.EventName = source
    coordinator.EventAction = event
    coordinator.EventTime = datetime(2026, 12, 18, 9, 0, 0)
    return coordinator._convert()


def test_disarm_by_keyfob_on_a_powermaster(decoder):
    data = _convert(decoder, pm=True, source=67, event=85)
    assert data[PE_NAME] == "Fob 03"
    assert data[PE_EVENT] == "Disarmed"
    assert (data[PE_SOURCE_TYPE], data[PE_SOURCE_NUMBER], data[PE_SOURCE_CODE], data[PE_EVENT_CODE]) == ("fob", 3, 67, 85)


def test_powermaster_keypad_is_not_reported_as_a_zone(decoder):
    """Keypads start at 145; masking that to 7 bits used to give Zone 17."""
    data = _convert(decoder, pm=True, source=145, event=82)
    assert data[PE_NAME] == "Pad 01"
    assert (data[PE_SOURCE_TYPE], data[PE_SOURCE_NUMBER]) == ("pad", 1)


def test_system_event_has_no_source_number(decoder):
    data = _convert(decoder, pm=True, source=0, event=96)
    assert data[PE_SOURCE_TYPE] == "system"
    assert PE_SOURCE_NUMBER not in data


def test_event_types_are_stable_english_slugs():
    assert panel_activity_event_type(82) == "armed_away"
    assert panel_activity_event_type(81) == "armed_home"
    assert panel_activity_event_type(85) == "disarmed"
    assert panel_activity_event_type(11) == "panic_from_keyfob"
    assert panel_activity_event_type(500) == "unknown"
    assert panel_activity_event_type(None) == "unknown"
    assert panel_activity_event_type("82") == "unknown"
    assert "unknown" in PANEL_ACTIVITY_EVENT_TYPES
    assert len(PANEL_ACTIVITY_EVENT_TYPES) == len(set(PANEL_ACTIVITY_EVENT_TYPES))


def test_attributes():
    when = datetime(2026, 12, 18, 9, 0, 0)
    data = {PE_NAME: "Fob 03", PE_EVENT: "Disarmed", PE_EVENT_CODE: 85, PE_SOURCE_TYPE: "fob",
            PE_SOURCE_NUMBER: 3, PE_SOURCE_CODE: 67, PE_TIME: when, PE_PARTITION: 1}
    assert panel_activity_attributes(data) == {
        "event": "Disarmed", "event_code": 85, "source": "Fob 03", "source_type": "fob",
        "source_number": 3, "source_code": 67, "partition": 1, "panel_time": when.isoformat(),
    }
    assert "source_number" not in panel_activity_attributes({PE_SOURCE_TYPE: "system"})


# ---- merging a status copy of a state change with the event that names the source ----
# These drive the real pipeline (addEvent, the 1 s timer, the duplicate filter, the hold) on a fake clock.

import asyncio
from datetime import timedelta

from custom_components.visonic.direct import panel_activity as pa
from custom_components.visonic.direct import panel_event_coordinator as pec

T0 = datetime(2026, 12, 18, 21, 29, 33)


class _Clock:
    """Fake monotonic clock plus async_call_later that fires timers when the clock is advanced."""

    def __init__(self):
        self.now = 1000.0
        self.timers = []

    def call_later(self, _hass, delay, action):
        entry = {"due": self.now + delay, "action": action, "live": True}
        self.timers.append(entry)

        def cancel():
            entry["live"] = False

        return cancel

    def advance(self, seconds):
        end = self.now + seconds
        while True:
            due = sorted((t for t in self.timers if t["live"] and t["due"] <= end), key=lambda t: t["due"])
            if not due:
                break
            timer = due[0]
            timer["live"] = False
            self.now = timer["due"]
            result = timer["action"](None)
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        self.now = end


@pytest.fixture
def pipeline(decoder, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(pa, "async_call_later", clock.call_later)
    monkeypatch.setattr(pa.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(pec, "async_call_later", clock.call_later)
    sent = []  # what the event entity receives
    bus = []  # what the bus event receives, unchanged by the merge
    merger = pa.PanelActivityMerger(None, lambda d: sent.append((round(clock.now - 1000.0, 1), d)))

    def to_bus(_condition, d):
        bus.append(d)
        merger.add(dict(d))

    coordinator = PanelEventCoordinator(
        hass=None, entry=None, callbackSender=to_bus, language_decoder=decoder, logger=_Logger(), ispm=True,
    )
    coordinator.merger = merger
    coordinator.bus = bus

    def add(at, source, event):
        clock.advance(at - (clock.now - 1000.0))
        coordinator.addEvent(pm=True, data={PE_NAME: source, PE_EVENT: event, PE_TIME: T0 + timedelta(seconds=at)})

    return coordinator, sent, clock, add


def _sent(sent):
    return [(d[PE_EVENT_CODE], d[PE_NAME]) for _t, d in sent]


def test_live_order_system_bypass_named_sends_one_arm(pipeline):
    """Seen live: armed home from the status message, an automatic bypass, then armed home by Fob 02."""
    _c, sent, clock, add = pipeline
    add(0.0, 0, 81)
    add(0.3, 32, 92)
    add(0.6, 66, 81)
    clock.advance(10)
    assert _sent(sent) == [(92, "Zone 32"), (81, "Fob 02")]


def test_named_then_status_copy_drops_the_copy(pipeline):
    _c, sent, clock, add = pipeline
    add(0.0, 66, 85)
    add(1.5, 0, 85)
    clock.advance(10)
    assert _sent(sent) == [(85, "Fob 02")]


def test_quick_arm_by_fob_replaces_the_armed_away_copy(pipeline):
    _c, sent, clock, add = pipeline
    add(0.0, 0, 82)
    add(0.5, 66, 84)
    clock.advance(10)
    assert _sent(sent) == [(84, "Fob 02")]


def test_status_copy_alone_is_sent_once_after_the_hold(pipeline):
    """A disarm inside the exit delay only ever arrives as System; it must still be sent."""
    _c, sent, clock, add = pipeline
    add(0.0, 0, 85)
    clock.advance(1 + pa.SYSTEM_SOURCE_HOLD - 0.1)
    assert sent == []
    clock.advance(10)
    assert _sent(sent) == [(85, "System")]


def test_other_system_events_are_not_held(pipeline):
    """AC fail from the panel itself keeps its old timing: sent by the 1 s timer, no hold."""
    _c, sent, clock, add = pipeline
    add(0.0, 0, 43)
    clock.advance(1.05)
    assert [(t, code) for t, (code, _n) in zip([t for t, _ in sent], _sent(sent))] == [(1.0, 43)]


def test_held_copy_keeps_its_place_before_a_later_named_event(pipeline):
    """Disarmed (System, in the exit delay) then armed away by a fob: the order must stay disarm, arm."""
    _c, sent, clock, add = pipeline
    add(0.0, 0, 85)
    add(2.0, 66, 82)
    clock.advance(10)
    assert _sent(sent) == [(85, "System"), (82, "Fob 02")]


def test_flush_on_stop_sends_held_copies(pipeline):
    coordinator, sent, clock, add = pipeline
    add(0.0, 0, 85)
    clock.advance(1.5)
    coordinator.merger.flush()
    clock.advance(10)
    assert _sent(sent) == [(85, "System")]


def test_bus_event_is_unchanged_by_the_merge(pipeline):
    """The visonic_alarm_panel_state bus event still gets both copies, as before this change."""
    coordinator, sent, clock, add = pipeline
    add(0.0, 0, 81)
    add(0.3, 32, 92)
    add(0.6, 66, 81)
    clock.advance(10)
    assert [(d[PE_EVENT_CODE], d[PE_NAME]) for d in coordinator.bus] == [(81, "System"), (92, "Zone 32"), (81, "Fob 02")]
    assert _sent(sent) == [(92, "Zone 32"), (81, "Fob 02")]


def test_translations_cover_every_event_type():
    import json
    import pathlib

    en = json.loads((pathlib.Path(__file__).parents[2] / "custom_components/visonic/translations/en.json").read_text())
    states = en["entity"]["event"]["panel_activity"]["state_attributes"]["event_type"]["state"]
    assert set(states) == set(PANEL_ACTIVITY_EVENT_TYPES)


def test_an_alarm_after_a_held_copy_keeps_its_order(pipeline):
    """Only the bypass that comes with arming may pass a held copy; an alarm must not."""
    _c, sent, clock, add = pipeline
    add(0.0, 0, 85)
    add(1.5, 3, 1)
    clock.advance(10)
    assert _sent(sent) == [(85, "System"), (1, "Zone 03")]
