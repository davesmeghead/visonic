"""Panel configuration entities: naming rules, curated tables, discovery and entity behaviour.

Runs without Home Assistant. ``naming.py`` and ``settings_map.py`` are standard library only
and are loaded by file path. ``entities.py`` is loaded by file path too, under a throwaway
package, with a minimal stand-in for the handful of Home Assistant names it imports and a fake
manager over the real settings map. The stand-ins are removed again after the module's tests.

What this guards, mechanically:

* every unique_id suffix is lowercase letters and underscores, so the integration's pruning of
  removed zones (``visonic_z13[_a-z]*``) covers the config entities;
* the curated tables only name settings the shipped map has, with usable options;
* device record fields, partition bits and sensitive settings never become entities;
* option labels map back to exactly the raw value they came from;
* the hooks in select.py, switch.py and button.py are lazy and guarded.

Run with:  python3 -m pytest tests/panel_config/test_entities_static.py -q
"""

import asyncio
import enum
import importlib.util
import pathlib
import re
import sys
import types

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
INTEGRATION_DIR = REPO / "custom_components" / "visonic"
PANEL_CONFIG_DIR = INTEGRATION_DIR / "panel_config"
MAP_FILE = PANEL_CONFIG_DIR / "maps" / "pmax_8_63.json"
ROOT = "_visonic_entities_under_test"

# platform_manager.rationalise_ha_devices: unique_ids it prunes with a removed zone (panel 0)
PRUNE_ZONE = re.compile(r"visonic_z\d{1,2}[_a-z]*")
PRUNE_ANY = re.compile(r"visonic_(z|x|d|kf|kp|kt|du|rp)\d{1,2}[_a-z]*")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses needs the module registered before exec
    spec.loader.exec_module(mod)
    return mod


naming = _load("_visonic_naming_under_test", PANEL_CONFIG_DIR / "naming.py")
sm = _load("_visonic_settings_map_for_entities", PANEL_CONFIG_DIR / "settings_map.py")


@pytest.fixture(scope="module")
def smap():
    return sm.SettingsMap.load(MAP_FILE)


# ------------------------------------------------------------------------------------ naming


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("1. Exit/Entry 1", "Exit/Entry 1"),
        ("10.Emergency", "Emergency"),
        ("12.Non-Alarm", "Non-Alarm"),
        ("8. 24h silent", "24h Silent"),
        ("17.Guard keybox", "Guard keybox"),
        ("Wired Sensor", "Wired Sensor"),
        ("N/A", "N/A"),
        ("chime OFF", "Chime OFF"),
        ("melody-chime", "Melody-Chime"),
        ("zone name-chime", "Zone Name-Chime"),
        ("Black   White", "Black White"),
        ("  in  0 seconds ", "In 0 Seconds"),
        ("after 1 alarm", "After 1 Alarm"),
        ("3 minutes", "3 Minutes"),
        ("- 3", "- 3"),
        ("+ 1", "+ 1"),
        ("1", "1"),
        ("19", "19"),
        ("1.5 seconds", "1.5 Seconds"),
        ("Resol.160 x 120", "Resol.160 x 120"),
        ("YES - no delay", "YES - no delay"),
        ("gas / co siren", "Gas / Co Siren"),
        ("don't care", "Don't Care"),
        ("MAX", "MAX"),
        ("", ""),
        (None, ""),
    ],
)
def test_clean_label(raw, want):
    assert naming.clean_label(raw) == want


def test_option_map_keeps_order_and_hides():
    options = {4: "1. Exit/Entry 1", 5: "2. Exit/Entry 2", 0: "12.Non-Alarm", 254: "Wired Sensor", 255: "N/A"}
    assert naming.option_map(options, {254, 255}) == {"Exit/Entry 1": 4, "Exit/Entry 2": 5, "Non-Alarm": 0}
    assert list(naming.option_map(options)) == ["Exit/Entry 1", "Exit/Entry 2", "Non-Alarm", "Wired Sensor", "N/A"]


def test_option_map_is_lossless():
    # collisions after cleaning, an empty label, string keys as in raw JSON, a bad key
    options = {"1": "on", 2: "On", 3: " ON ", 4: "", 5: "1. on", "x": "skipped"}
    got = naming.option_map(options)
    assert sorted(got.values()) == [1, 2, 3, 4, 5]
    assert len(got) == 5
    assert got["On"] == 1 and got["On (2)"] == 2 and got["4"] == 4
    assert naming.option_map(None) == {}
    assert naming.option_map({}) == {}


@pytest.mark.parametrize(
    ("key", "want"),
    [
        ("EE_ZONE_CHIME", "zone_chime"),
        ("EE_DET_CONT_REED_SWITCH_N1", "det_cont_reed_switch_n_one"),
        ("EE_DETECTOR_CONTACT_INPUT_1", "detector_contact_input_one"),
        ("EE_ZONES_ENROLLED_PARTITON+0", "zones_enrolled_partiton_zero"),
        ("EE_DET_TEMP_FREEZING 12", "det_temp_freezing_one_two"),
        ("  ee_dd243_entry_dly_2 ", "dd_two_four_three_entry_dly_two"),
        ("123", "one_two_three"),
        ("+++", ""),
    ],
)
def test_slug_from_key(key, want):
    got = naming.slug_from_key(key)
    assert got == want
    assert naming.is_slug(got) or got == ""


@pytest.mark.parametrize("bad", ["", "a1", "A", "a__b", "_a", "a_", "a-b", "a b", None, 3])
def test_is_slug_rejects(bad):
    assert not naming.is_slug(bad)


def test_every_zone_base_key_gives_a_prunable_slug(smap):
    for setting in smap.for_zone(13):
        slug = naming.slug_from_key(setting.base)
        assert naming.is_slug(slug), setting.base
        assert PRUNE_ZONE.fullmatch(f"visonic_z13_cfg_{slug}")


# ------------------------------------------------------------------------------------ hooks


@pytest.mark.parametrize(
    ("filename", "function"),
    [("select.py", "async_setup_selects"), ("switch.py", "async_setup_switches"), ("button.py", "async_setup_buttons")],
)
def test_hook_is_lazy_and_guarded(filename, function):
    text = (INTEGRATION_DIR / filename).read_text(encoding="utf-8")
    block = (
        "    try:\n"
        f"        from .panel_config.entities import {function}  # noqa: PLC0415\n"
        "\n"
        f"        {function}(hass, entry, async_add_entities)\n"
        "    except Exception:  # noqa: BLE001\n"
        "        _LOGGER.exception("
    )
    assert text.count(block) == 1, f"{filename}: guarded hook missing or changed"
    assert text.count("panel_config.entities") == 1


def test_no_top_level_import_of_panel_config_in_the_base_integration():
    offenders = []
    for path in sorted(INTEGRATION_DIR.glob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.match(r"(from|import)\s", line) and "panel_config" in line:
                offenders.append(f"{path.name}:{number}")
    assert not offenders, offenders


def test_entities_module_setup_functions_are_plain_functions():
    # a hook calls them without await: an ``async def`` would silently do nothing
    text = (PANEL_CONFIG_DIR / "entities.py").read_text(encoding="utf-8")
    for function in ("async_setup_selects", "async_setup_switches", "async_setup_buttons"):
        assert re.search(rf"^def {function}\(", text, re.MULTILINE), function
        assert not re.search(rf"^async def {function}\(", text, re.MULTILINE), function


# ------------------------------------------------------------------- Home Assistant stand-ins


class _HomeAssistantError(Exception):
    pass


class _Entity:
    """The few Entity behaviours entities.py relies on."""

    hass = None
    entity_id = None
    _attr_available = True

    def async_on_remove(self, func):
        self.__dict__.setdefault("on_remove", []).append(func)

    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    async def async_remove(self, *, force_remove=False):
        """Entity.async_remove: off the state machine, the registry entry stays."""
        self.removed_objects = getattr(self, "removed_objects", 0) + 1
        await self.async_will_remove_from_hass()

    def async_write_ha_state(self):
        assert self.hass is not None, "state written before the entity was added"
        self.writes = getattr(self, "writes", 0) + 1

    @property
    def available(self):
        return self._attr_available

    @property
    def name(self):
        return self._attr_name

    @property
    def unique_id(self):
        return self._attr_unique_id

    @property
    def device_info(self):
        return self._attr_device_info

    @property
    def entity_category(self):
        return self._attr_entity_category

    @property
    def enabled_default(self):
        return getattr(self, "_attr_entity_registry_enabled_default", True)


class _DeviceInfo:
    def __init__(self, **fields):
        self.fields = fields
        self.identifiers = fields.get("identifiers")


class _EntityCategory(enum.Enum):
    CONFIG = "config"
    DIAGNOSTIC = "diagnostic"


def _slugify(text):
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


class _Later:
    """Stand-in for async_call_later: records the calls, the test fires them."""

    def __init__(self):
        self.pending = []

    def __call__(self, hass, delay, action):
        item = [delay, action]
        self.pending.append(item)

        def cancel():
            if item in self.pending:
                self.pending.remove(item)

        return cancel

    def fire(self):
        fired, self.pending = self.pending, []
        for _delay, action in fired:
            asyncio.run(action(None))
        return len(fired)


class _Registry:
    """Device registry stand-in: devices of config entry ``entry1`` by identifier."""

    def __init__(self):
        self.identifiers = set()
        self.lookups = []

    def async_get_device_by_identifier(self, identifier, config_entry_id):
        self.lookups.append(config_entry_id)
        return object() if identifier in self.identifiers and config_entry_id == "entry1" else None


class _OldRegistry:
    """A registry without the per config entry lookup."""

    def __init__(self):
        self.identifiers = set()

    def async_get_device(self, identifiers=None, connections=None):
        return object() if identifiers and identifiers <= self.identifiers else None


class _EntityRegistry:
    """Entity registry stand-in: entries of the entities the test added to hass."""

    def __init__(self):
        self.entries = {}  # (domain, platform, unique_id) -> entity_id
        self.removed = []

    def async_get_entity_id(self, domain, platform, unique_id):
        return self.entries.get((domain, platform, unique_id))

    def async_remove(self, entity_id):
        self.removed.append(entity_id)
        self.entries = {k: v for k, v in self.entries.items() if v != entity_id}


class _EntryState(enum.Enum):
    LOADED = "loaded"
    NOT_LOADED = "not_loaded"


class _EntryChange(enum.StrEnum):
    ADDED = "added"
    UPDATED = "updated"


DISPATCH: list = []  # (signal, target) from async_dispatcher_connect


def _dispatcher_connect(hass, signal, target):
    DISPATCH.append((signal, target))
    return lambda: DISPATCH.remove((signal, target))


class _ConfigEntries:
    def __init__(self):
        self.reloads = []

    def async_schedule_reload(self, entry_id):
        self.reloads.append(entry_id)


class _Hass:
    def __init__(self):
        self.data = {}
        self.device_registry = _Registry()
        self.entity_registry = _EntityRegistry()
        self.config_entries = _ConfigEntries()

    def async_create_task(self, coro, name=None):
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class _Coordinator:
    def __init__(self):
        self.data = None
        self.listeners = {}
        self._next = 0

    def is_connected(self):
        return self.data is not None and self.data.connected

    def async_add_listener(self, update_callback, context=None):
        self._next += 1
        key = self._next
        self.listeners[key] = update_callback
        return lambda: self.listeners.pop(key)

    def fire(self):
        for update_callback in list(self.listeners.values()):
            update_callback()

    def set_zones(self, zones, connected=True):
        self.data = types.SimpleNamespace(zones={z: object() for z in zones}, connected=connected)


class _Entry:
    def __init__(self, coordinator, kind="ethernet", panel_id=0):
        self.entry_id = "entry1"
        self.data = {"type": kind}
        self.options = {"panel_config": True}
        self.state = _EntryState.LOADED
        self.runtime_data = types.SimpleNamespace(coordinator=coordinator, panel_id=panel_id)
        self.unload = []

    def async_on_unload(self, func):
        self.unload.append(func)


class _Manager:
    """The PanelConfigManager API entities.py is written against, over the real settings map."""

    def __init__(self, settings_map):
        self.supported = True
        self.ready = False
        self.map = settings_map
        self.records = {}
        self.values = {}
        self.interest = []
        self.listeners = []
        self.set_calls = []
        self.refresh_calls = []
        self.set_error = None
        self.fail_zone_settings = set()
        self.record_calls = 0

    def async_add_listener(self, cb):
        self.listeners.append(cb)
        return lambda: self.listeners.remove(cb)

    def notify(self):
        for cb in list(self.listeners):
            cb()

    def register_interest(self, setting):
        self.interest.append(setting)
        return lambda: self.interest.remove(setting)

    def raw_value(self, setting):
        return self.values.get(id(setting))

    def zone_record(self, zone):
        self.record_calls += 1
        return self.records.get(zone)

    def zone_settings(self, zone):
        # the same filter as manager.py: applies to the device class, has options, not a record field
        record = self.records.get(zone)
        if not self.ready or not record or not record["state"]:
            return []
        if zone in self.fail_zone_settings:
            raise RuntimeError("zone_settings broke")
        rf_class = record["rf_class"]

        def lookup(key):
            if "SUBTYPE" in key:
                return rf_class
            return self.values.get(id(self.map.get(key)))  # partitioning: not read, so unknown

        return [
            s
            for s in self.map.for_zone(zone)
            if not s.sensitive
            and s.options
            and s.type in ("BYTE", "BITS")  # as manager.py: BYTES is read, never an entity
            and not re.search(r"_(RFID|ENROLLED|SUBTYPE)$", s.base)
            and self.map.applies(s, lookup)
        ]

    def panel_settings(self):
        return [
            s
            for s in self.map
            if s.device is None and not s.sensitive and s.show and s.options and s.type in ("BYTE", "BITS")
        ]

    def device_settings(self, kind, number):
        # as manager.py: an unknown subtype does not hide a setting
        if not self.ready:
            return []
        return [
            s
            for s in self.map.for_device(kind, number)
            if not s.sensitive
            and s.options
            and s.type in ("BYTE", "BITS")
            and not re.search(r"_(RFID|ENROLLED|SUBTYPE)$", s.base)
        ]

    async def async_refresh(self, scope="enabled", *, requested=False):
        self.refresh_calls.append(scope if not requested else (scope, "requested"))
        return {}

    async def async_set(self, setting, value):
        self.set_calls.append((setting, value))
        if self.set_error is not None:
            raise self.set_error
        old = self.values.get(id(setting))
        self.values[id(setting)] = value
        self.notify()
        return {"key": setting.key, "old": old, "new": value, "verified": True}

    def enrol(self, zone, rf_class, state=1):
        self.records[zone] = {"rf_class": rf_class, "state": state, "enrol_id": None, "class_name": None}


class _World:
    """One config entry with a fake hass, coordinator, manager and the loaded entities module."""

    def __init__(self, module, later, settings_map, kind="ethernet"):
        self.module = module
        self.later = later
        later.pending.clear()
        self.hass = _Hass()
        self.coordinator = _Coordinator()
        self.entry = _Entry(self.coordinator, kind)
        self.manager = _Manager(settings_map)
        self.manager_requests = 0
        self.added = {"select": [], "switch": [], "button": []}
        DISPATCH.clear()
        module._test_world = self  # read by the fake manager module and device registry

    def setup(self, *platforms):
        functions = {
            "select": self.module.async_setup_selects,
            "switch": self.module.async_setup_switches,
            "button": self.module.async_setup_buttons,
        }
        for platform in platforms or ("select", "switch", "button"):
            functions[platform](self.hass, self.entry, self.added[platform].extend)

    def panel_device(self):
        self.hass.device_registry.identifiers.add(("visonic", "Visonic Alarm"))

    def zone_device(self, zone):
        self.hass.device_registry.identifiers.add(("visonic", f"visonic_z{zone:02d}"))

    def start(self, zones, rf_class=45):
        """Panel connected, devices registered, manager refreshed: everything discoverable."""
        self.panel_device()
        for zone in zones:
            self.zone_device(zone)
            self.manager.enrol(zone, rf_class)
        self.coordinator.set_zones(zones)
        self.manager.ready = True
        self.manager.notify()

    def entities(self, platform=None):
        if platform is not None:
            return list(self.added[platform])
        return self.added["select"] + self.added["switch"] + self.added["button"]

    def by_uid(self, unique_id):
        hits = [e for e in self.entities() if e.unique_id == unique_id]
        assert len(hits) == 1, (unique_id, [e.unique_id for e in self.entities()])
        return hits[0]

    def add_to_hass(self, entity):
        entity.hass = self.hass
        entity.entity_id = f"test.{entity.unique_id}"
        asyncio.run(entity.async_added_to_hass())
        entity.async_write_ha_state()
        entity.writes = 0
        return entity

    def remove_from_hass(self, entity):
        asyncio.run(entity.async_will_remove_from_hass())
        for func in entity.__dict__.pop("on_remove", []):
            func()
        entity.hass = None


@pytest.fixture(scope="module")
def loaded():
    """entities.py loaded under a throwaway package with Home Assistant stand-ins."""
    later = _Later()
    saved = {}
    created = []

    def install(name, **attrs):
        saved.setdefault(name, sys.modules.get(name))
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        created.append(name)
        return mod

    def package(name, path=()):
        mod = install(name)
        mod.__path__ = [str(p) for p in path]
        return mod

    holder = {}

    def world():
        return holder["module"]._test_world

    package("homeassistant")
    package("homeassistant.components")
    install("homeassistant.components.button", ButtonEntity=type("ButtonEntity", (_Entity,), {}))
    install("homeassistant.components.select", SelectEntity=type("SelectEntity", (_Entity,), {}))
    install("homeassistant.components.switch", SwitchEntity=type("SwitchEntity", (_Entity,), {}))
    install(
        "homeassistant.config_entries",
        ConfigEntry=_Entry,
        ConfigEntryChange=_EntryChange,
        ConfigEntryState=_EntryState,
        SIGNAL_CONFIG_ENTRY_CHANGED="config_entry_changed",
    )
    install("homeassistant.const", CONF_TYPE="type", EntityCategory=_EntityCategory)
    install("homeassistant.core", HomeAssistant=_Hass, callback=lambda func: func)
    install("homeassistant.exceptions", HomeAssistantError=_HomeAssistantError)
    helpers = package("homeassistant.helpers")
    helpers.device_registry = install(
        "homeassistant.helpers.device_registry", async_get=lambda hass: hass.device_registry
    )
    helpers.entity_registry = install(
        "homeassistant.helpers.entity_registry", async_get=lambda hass: hass.entity_registry
    )
    install("homeassistant.helpers.entity", DeviceInfo=_DeviceInfo, Entity=_Entity)
    install("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    install("homeassistant.helpers.dispatcher", async_dispatcher_connect=_dispatcher_connect)
    install("homeassistant.helpers.event", async_call_later=later)
    install("homeassistant.util", slugify=_slugify)

    package(ROOT)
    install(f"{ROOT}.const", DOMAIN="visonic", CONF_PANEL_CONFIG="panel_config")
    install(
        f"{ROOT}.utils",
        create_sensor_unique_id=lambda panel, zone: _slugify(
            ("visonic_" if panel == 0 else f"visonic_p{panel}_") + f"Z{zone:0>2}"
        ),
        getAlarmPanelUniqueIdent=lambda panel: "Visonic Alarm" if panel == 0 else f"Visonic Alarm P{panel}",
        create_device_unique_id=lambda panel, prefix, number: _slugify(
            ("visonic_" if panel == 0 else f"visonic_p{panel}_") + f"{prefix}{number:02d}"
        ),
    )
    package(f"{ROOT}.panel_config", [PANEL_CONFIG_DIR])

    def async_get_manager(hass, entry):
        world().manager_requests += 1
        return world().manager

    install(f"{ROOT}.panel_config.manager", async_get_manager=async_get_manager)
    created.append(f"{ROOT}.panel_config.entities")
    created.append(f"{ROOT}.panel_config.naming")
    module = _load(f"{ROOT}.panel_config.entities", PANEL_CONFIG_DIR / "entities.py")
    holder["module"] = module
    try:
        yield module, later
    finally:
        for name in created:
            sys.modules.pop(name, None)
        for name, old in saved.items():
            if old is not None:
                sys.modules[name] = old


@pytest.fixture
def world(loaded, smap):
    module, later = loaded
    return _World(module, later, smap)


# ----------------------------------------------------------------------------- curated tables


def test_tables_are_well_formed(loaded):
    module, _ = loaded
    for table in (module.ZONE_ENTITIES, module.PANEL_ENTITIES):
        for key, desc in table.items():
            assert desc.platform in ("select", "switch"), key
            assert naming.is_slug(desc.slug), (key, desc.slug)
            assert desc.name == desc.name.strip() and desc.name, key
    panel_slugs = [desc.slug for desc in module.PANEL_ENTITIES.values()]
    assert len(panel_slugs) == len(set(panel_slugs))


def test_enabled_by_default_is_exactly_the_agreed_set(loaded):
    module, _ = loaded
    zone_on = {key for key, desc in module.ZONE_ENTITIES.items() if desc.enabled_default}
    assert zone_on == {"EE_ZONE_DESCRIPT", "EE_ZONE_TYPE", "EE_DET_CONT_REED_SWITCH_N1", "EE_DETECTOR_SHOCK_REED_SW"}
    assert module.ZONE_ENTITIES["EE_ZONE_CHIME"].enabled_default is False
    assert module.ZONE_ENTITIES["EE_ZONE_TYPE"].enabled_default is True  # user decision 17 Dec
    panel_on = {key for key, desc in module.PANEL_ENTITIES.items() if desc.enabled_default}
    assert panel_on == {
        "EE_KP_BEEPS_VOL_LEVEL",
        "EE_EXIT_ENTRY_BEEPS_VOL_LEVEL",
        "EE_CHIME_SIGNAL_VOL_LEVEL",
        "EE_CONFIRM_BEEPS_VOL_LEVEL",
        "EE_TROUBLE_BEEPS_VOL_LEVEL",
        "EE_VOICE_VOLUME_VOL_LEVEL",
        "EE_VOICE_OPTIONS",
        "EE_SQUAWK_OPTION",
    }
    # v1 leaves these out on purpose
    for key in ("EE_OPERATION_MODE", "EE_PARTITIONIG_SET", "EE_AUTOARM_TIME_HOUR"):
        assert key not in module.PANEL_ENTITIES
    assert module.ZONE_ENTITIES["EE_DETECTOR_SHOCK_SENSITIVITY"].platform == "select"
    assert module.ZONE_ENTITIES["EE_DETECTOR_SHOCK_SENSITIVITY"].enabled_default is False


def _check_desc_against(setting, desc):
    assert not setting.sensitive, setting.key
    assert setting.options, setting.key
    if desc.platform == "switch":
        assert set(setting.options) == {desc.on_value, desc.off_value}, setting.key
    else:
        assert desc.hidden <= set(setting.options), setting.key
        labels = naming.option_map(setting.options, desc.hidden)
        assert sorted(labels.values()) == sorted(set(setting.options) - desc.hidden), setting.key


def test_zone_table_matches_the_shipped_map(loaded, smap):
    module, _ = loaded
    for zone in (1, 13, 64):
        by_base = {s.base: s for s in smap.for_zone(zone)}
        for key, desc in module.ZONE_ENTITIES.items():
            assert key in by_base, f"zone {zone} has no {key}"
            _check_desc_against(by_base[key], desc)


def test_panel_table_matches_the_shipped_map(loaded, smap):
    module, _ = loaded
    duplicates = set(smap.duplicate_keys())
    for key, desc in module.PANEL_ENTITIES.items():
        setting = smap.get(key)
        assert setting is not None, key
        assert setting.device is None, key
        assert key not in duplicates, f"{key} is listed twice in the map: cannot be bound by key"
        _check_desc_against(setting, desc)
        assert module.panel_entity_desc(setting) is desc


def test_zone_type_never_offers_the_read_only_values(loaded, smap):
    module, _ = loaded
    setting = smap.zone("EE_ZONE_TYPE", 13)
    labels = naming.option_map(setting.options, module.ZONE_ENTITIES["EE_ZONE_TYPE"].hidden)
    assert 254 not in labels.values() and 255 not in labels.values()
    assert len(labels) == 19
    assert labels["Perimeter"] == 7 and labels["Non-Alarm"] == 0 and labels["24h Silent"] == 9
    location = smap.zone("EE_ZONE_DESCRIPT", 13)
    labels = naming.option_map(location.options, module.ZONE_ENTITIES["EE_ZONE_DESCRIPT"].hidden)
    assert 31 not in labels.values() and len(labels) == 31


def test_deny_list_for_uncurated_zone_settings(loaded, smap):
    module, _ = loaded
    kept = []
    for setting in smap.for_zone(13):
        desc = module.zone_entity_desc(setting)
        if (
            re.search(r"RFID|ENROLLED|SUBTYPE|PARTITON", setting.base)
            or setting.base in module.ZONE_SKIP
            or setting.type == "BYTES"
        ):
            assert desc is None, setting.base
        elif desc is not None:
            kept.append(setting.base)
            assert naming.is_slug(desc.slug)
            if setting.base not in module.ZONE_ENTITIES:
                assert desc.platform == "select" and desc.enabled_default is False
                assert desc.name and desc.name[0].isupper()
    # every zone setting with options is either denied on purpose or surfaced
    # 44 per zone: RFID, ENROLLED, SUBTYPE, 3 partition bits, and one BYTES (motion disarm activity)
    assert len(kept) == 44 - 6 - 1


# ---------------------------------------------------------------------------------- discovery


def test_nothing_for_a_non_ethernet_entry(loaded, smap):
    module, later = loaded
    for kind in ("serial", "visonic_cloud_server"):
        world = _World(module, later, smap, kind)
        world.setup()
        assert world.manager_requests == 0
        assert not world.coordinator.listeners and not world.manager.listeners


def test_nothing_when_the_manager_is_unsupported(world):
    world.manager.supported = False
    world.setup()
    assert not world.coordinator.listeners and not world.manager.listeners


def test_nothing_before_the_panel_is_known(world):
    world.setup()
    assert world.entities() == []
    world.coordinator.fire()  # coordinator.data is still None
    assert world.entities() == []
    world.coordinator.set_zones([1, 2])
    world.manager.enrol(1, 45)
    world.manager.enrol(2, 1)
    world.coordinator.fire()  # manager not ready, no devices registered
    assert world.entities() == []
    world.manager.ready = True
    world.manager.notify()  # ready, but the devices are not in the registry yet
    assert world.entities() == []
    world.panel_device()
    world.zone_device(1)
    world.coordinator.fire()
    uids = {e.unique_id for e in world.entities()}
    assert "visonic_alarm_cfg_refresh" in uids
    assert "visonic_alarm_cfg_chime_volume" in uids
    assert "visonic_z01_cfg_chime" in uids
    assert not any(uid.startswith("visonic_z02") for uid in uids)  # zone 2 device not registered
    world.zone_device(2)
    world.coordinator.fire()
    assert any(e.unique_id.startswith("visonic_z02") for e in world.entities())


def test_device_lookup_is_scoped_to_the_config_entry_with_a_fallback(world):
    world.setup("select")
    world.start([1])
    assert world.entities("select")
    assert set(world.hass.device_registry.lookups) == {"entry1"}

    older = _World(world.module, world.later, world.manager.map)
    older.hass.device_registry = _OldRegistry()
    older.setup("select")
    older.start([1])
    assert {e.unique_id for e in older.entities("select")} == {e.unique_id for e in world.entities("select")}


def test_refresh_button_does_not_wait_for_the_manager(world):
    world.setup("button")
    world.coordinator.set_zones([])
    world.coordinator.fire()
    assert world.entities() == []  # no panel device yet
    world.panel_device()
    world.coordinator.fire()
    world.coordinator.fire()
    (button,) = world.entities("button")
    assert button.unique_id == "visonic_alarm_cfg_refresh"
    assert button.name == "Refresh panel configuration"
    assert button.device_info.fields == {"identifiers": {("visonic", "Visonic Alarm")}}
    world.add_to_hass(button)
    assert button.available
    asyncio.run(button.async_press())
    assert world.manager.refresh_calls == [("enabled", "requested")]  # a person: sessions allowed
    world.coordinator.set_zones([], connected=False)
    world.coordinator.fire()
    assert not button.available and button.writes == 1


def test_scans_never_add_an_entity_twice(world):
    world.setup()
    world.start([1, 2, 3])
    first = [e.unique_id for e in world.entities()]
    assert len(first) == len(set(first))
    for _ in range(3):
        world.coordinator.fire()
        world.manager.notify()
    assert [e.unique_id for e in world.entities()] == first


def test_panel_entities(world, loaded):
    module, _ = loaded
    world.setup()
    world.start([])
    selects = {e.unique_id: e for e in world.entities("select")}
    switches = {e.unique_id: e for e in world.entities("switch")}
    want = {f"visonic_alarm_cfg_{desc.slug}": desc for desc in module.PANEL_ENTITIES.values()}
    assert set(want) <= set(selects) | set(switches)  # curated ids unchanged (they are deployed)
    for uid, entity in {**selects, **switches}.items():
        desc = want.get(uid)
        if desc is None:  # uncurated: always disabled by default
            assert entity.enabled_default is False, uid
            assert entity._setting.device is None and not entity._setting.sensitive
            desc = entity._desc
        assert (uid in switches) == (desc.platform == "switch")
        assert entity.name == desc.name
        assert entity.enabled_default is desc.enabled_default
        assert entity.entity_category is _EntityCategory.CONFIG
        assert entity.device_info.fields == {"identifiers": {("visonic", "Visonic Alarm")}}
        assert not PRUNE_ANY.fullmatch(uid), "a panel entity must never be pruned as a zone"
    assert selects["visonic_alarm_cfg_chime_volume"].options == ["MAX", "MID", "MIN", "OFF"]


def test_zone_entities_for_every_device_class(loaded, smap):
    module, later = loaded
    classes = sorted(smap.rf_classes_by_kind["zone"])
    assert 45 in classes and 4 in classes
    zones = list(range(1, 65))
    for rf_class in classes:
        world = _World(module, later, smap)
        world.setup("select", "switch")
        world.start(zones, rf_class)
        per_zone = {}
        for entity in world.entities():
            uid = entity.unique_id
            if uid.startswith("visonic_alarm_"):
                continue
            assert PRUNE_ZONE.fullmatch(uid), uid
            zone = int(uid[9:11])
            per_zone.setdefault(zone, []).append(entity)
            assert entity.device_info.fields == {"identifiers": {("visonic", f"visonic_z{zone:02d}")}}
            assert entity.entity_category is _EntityCategory.CONFIG
            setting = entity._setting
            assert setting.device == {"kind": "zone", "number": zone}
            assert not setting.sensitive
            assert not re.search(r"RFID|ENROLLED|SUBTYPE|PARTITON", setting.base), uid
            assert setting.base not in module.ZONE_SKIP
            assert entity.enabled_default is (
                setting.base in ("EE_ZONE_DESCRIPT", "EE_ZONE_TYPE", "EE_DET_CONT_REED_SWITCH_N1", "EE_DETECTOR_SHOCK_REED_SW")
            )
            if isinstance(entity, module.PanelConfigSelect):
                hidden = entity._desc.hidden
                assert entity.options and len(entity.options) == len(set(entity.options))
                for raw in setting.options:
                    if raw in hidden:
                        assert raw not in entity._to_label
                    else:
                        assert entity._to_raw[entity._to_label[raw]] == raw
            else:
                assert {entity._desc.on_value, entity._desc.off_value} == set(setting.options)
        assert sorted(per_zone) == zones, f"class {rf_class}"
        sizes = {len(v) for v in per_zone.values()}
        assert len(sizes) == 1, f"class {rf_class}: zones differ {sizes}"
        for zone, entities in per_zone.items():
            uids = [e.unique_id for e in entities]
            assert len(uids) == len(set(uids)), (rf_class, zone)
            assert f"visonic_z{zone:02d}_cfg_zone_type" in uids
            assert f"visonic_z{zone:02d}_cfg_zone_location" in uids
            assert f"visonic_z{zone:02d}_cfg_soak_test" in uids


def test_class_specific_entities(world):
    world.setup("select", "switch")
    world.panel_device()
    for zone, rf_class in ((1, 45), (2, 41), (3, 4), (4, 1), (5, 26)):
        world.zone_device(zone)
        world.manager.enrol(zone, rf_class)
    world.coordinator.set_zones([1, 2, 3, 4, 5])
    world.manager.ready = True
    world.manager.notify()

    def slugs(zone):
        prefix = f"visonic_z{zone:02d}_cfg_"
        return {e.unique_id[len(prefix):] for e in world.entities() if e.unique_id.startswith(prefix)}

    common = {"zone_type", "zone_location", "soak_test"}
    assert slugs(1) == common | {"chime"}  # 104 MC-302V: no alarm LED in the map
    assert slugs(2) == common | {"chime", "alarm_led"}
    assert slugs(4) == common | {"chime", "alarm_led", "motion_event_counter"}  # disarm_activity: BYTES
    assert {"cam_image_colour", "cam_image_resolution", "cam_image_quality", "cam_microphone"} <= slugs(3)
    assert "detector_motion_cam_ac_power_connect" in slugs(3)  # uncurated: a disabled select
    assert slugs(5) == common | {"temp_very_hot", "temp_cold", "temp_freezing", "temp_freezer"}
    uncurated = world.by_uid("visonic_z03_cfg_detector_motion_cam_ac_power_connect")
    assert uncurated.name == "Ac Power" and uncurated.enabled_default is False
    assert world.by_uid("visonic_z02_cfg_alarm_led").name == "Alarm LED"


def test_removed_zone_gets_fresh_entities_when_enrolled_again(world):
    world.setup("select", "switch")
    world.start([1, 2], 41)
    before = [e for e in world.entities() if e.unique_id.startswith("visonic_z02")]
    assert {e.unique_id for e in before} >= {"visonic_z02_cfg_alarm_led", "visonic_z02_cfg_chime"}
    old = {id(e) for e in world.entities()}
    world.coordinator.set_zones([1])  # zone 2 deleted: the integration removes device and entities
    world.coordinator.fire()
    assert {id(e) for e in world.entities()} == old
    world.manager.enrol(2, 1)  # a motion detector takes the slot
    world.coordinator.set_zones([1, 2])
    world.coordinator.fire()
    after = [e for e in world.entities() if id(e) not in old]
    assert all(e.unique_id.startswith("visonic_z02") for e in after)
    assert {e.unique_id for e in after} >= {"visonic_z02_cfg_alarm_led", "visonic_z02_cfg_motion_event_counter"}
    fresh = [e for e in after if e.unique_id == "visonic_z02_cfg_alarm_led"][0]
    assert fresh._setting.base == "EE_DETECTOR_MOTION_ALARM_LED"


def _register(world, platform="select"):
    """Put every entity of a platform into the entity registry stand-in, as HA would on add."""
    for entity in world.entities(platform):
        world.hass.entity_registry.entries.setdefault(
            (platform, "visonic", entity.unique_id), f"{platform}.{entity.unique_id}"
        )


def test_record_change_rebuilds_the_zone_entities(world):
    world.setup("select", "switch")
    world.panel_device()
    world.zone_device(7)
    world.manager.enrol(7, 0, state=0)  # the cache still shows an empty slot
    world.coordinator.set_zones([7])
    world.manager.ready = True
    world.manager.notify()
    assert not [e for e in world.entities() if e.unique_id.startswith("visonic_z07")]
    world.manager.enrol(7, 0)  # enrolled, class byte not there yet: the settings every class has
    world.manager.notify()
    first = {e.unique_id for e in world.entities() if e.unique_id.startswith("visonic_z07")}
    assert first == {"visonic_z07_cfg_zone_type", "visonic_z07_cfg_zone_location", "visonic_z07_cfg_soak_test"}
    _register(world, "select")
    _register(world, "switch")
    old = [e for e in world.entities() if e.unique_id.startswith("visonic_z07")]
    world.manager.enrol(7, 41)
    world.manager.notify()
    # the class-0 entities would stay unavailable for good (their rf_class no longer matches):
    # every one of them is a setting class 41 has too, so their registry entries stay (the
    # user's choices with them); new objects for the class-41 settings come after the delay
    assert world.hass.entity_registry.removed == []
    assert len([e for e in world.entities() if e.unique_id.startswith("visonic_z07")]) == len(old)  # none added yet
    assert [d for d, _ in world.later.pending if d == world.module.REBUILD_DELAY]
    world.coordinator.fire()  # an update before the timer adds nothing for the zone
    assert len([e for e in world.entities() if e.unique_id.startswith("visonic_z07")]) == len(old)
    world.later.fire()
    new = [e for e in world.entities() if e.unique_id.startswith("visonic_z07") and e not in old]
    assert {e.unique_id for e in new} == first | {"visonic_z07_cfg_chime", "visonic_z07_cfg_alarm_led"}
    assert all(e._rf_class == 41 for e in new)
    registry = world.hass.entity_registry
    assert all(
        registry.async_get_entity_id(p, "visonic", e.unique_id) for p in ("select", "switch") for e in world.entities(p)
        if e in new and e.unique_id in first
    )
    world.later.fire()
    world.manager.notify()
    assert len([e for e in world.entities() if e.unique_id.startswith("visonic_z07")]) == len(old) + len(new)


def test_discovery_failure_is_contained_and_keeps_progress(world, caplog):
    world.setup("select")
    world.manager.fail_zone_settings = {2}
    world.start([1, 2, 3])  # must not raise into the manager / coordinator listener loop
    uids = {e.unique_id for e in world.entities()}
    assert "visonic_z01_cfg_chime" in uids and "visonic_alarm_cfg_chime_volume" in uids
    assert not any(uid.startswith("visonic_z02") for uid in uids)
    world.coordinator.fire()
    world.coordinator.fire()
    assert sum("discovery failed" in r.getMessage() for r in caplog.records) == 1  # logged once
    world.manager.fail_zone_settings = set()
    world.coordinator.fire()
    uids = [e.unique_id for e in world.entities()]
    assert len(uids) == len(set(uids))
    assert "visonic_z02_cfg_chime" in uids and "visonic_z03_cfg_chime" in uids


def test_steady_state_updates_do_not_reread_device_records(world):
    world.setup("select", "switch")
    world.start(list(range(1, 13)), 41)
    for entity in world.entities():
        world.add_to_hass(entity)
    calls = world.manager.record_calls
    for _ in range(5):
        world.coordinator.fire()  # a sensor tripped, the 60 s poll, ...
    assert world.manager.record_calls == calls
    assert all(entity.writes == 0 for entity in world.entities())


def test_unload_removes_the_discovery_listeners(world):
    world.setup()
    assert len(world.coordinator.listeners) == 3 and len(world.manager.listeners) == 3
    for func in reversed(world.entry.unload):
        func()
    assert not world.coordinator.listeners and not world.manager.listeners
    assert not world.hass.data.get("visonic_panel_config_follow_up")


# ----------------------------------------------------------------------------------- entities


def _started(world, rf_class=41):
    world.setup("select", "switch")
    world.start([1], rf_class)
    return world


def test_select_state_and_write(world):
    _started(world)
    select = world.add_to_hass(world.by_uid("visonic_z01_cfg_zone_type"))
    setting = select._setting
    assert world.manager.interest == [setting]
    assert select.current_option is None and not select.available  # nothing read yet
    world.manager.values[id(setting)] = 7
    world.manager.notify()
    assert select.available and select.current_option == "Perimeter" and select.writes == 1
    world.manager.notify()
    world.coordinator.fire()
    assert select.writes == 1  # nothing changed: no state write

    asyncio.run(select.async_select_option("Interior"))
    assert world.manager.set_calls == [(setting, 12)]
    assert world.manager.set_calls[0][0] is setting  # the manager's own Setting object
    assert select.current_option == "Interior" and select.writes == 2

    world.manager.values[id(setting)] = 254  # read-only "Wired Sensor": shown as unknown
    world.manager.notify()
    assert select.available and select.current_option is None
    assert "Wired Sensor" not in select.options and "N/A" not in select.options
    world.manager.values[id(setting)] = 99  # not in the map at all
    world.manager.notify()
    assert select.available and select.current_option is None

    with pytest.raises(_HomeAssistantError):
        asyncio.run(select.async_select_option("Wired Sensor"))
    with pytest.raises(_HomeAssistantError):
        asyncio.run(select.async_select_option("nonsense"))
    assert len(world.manager.set_calls) == 1


def test_state_is_not_optimistic(world):
    _started(world)
    select = world.add_to_hass(world.by_uid("visonic_z01_cfg_chime"))
    setting = select._setting
    world.manager.values[id(setting)] = 0
    world.manager.notify()
    assert select.current_option == "Chime OFF"
    world.manager.set_error = _HomeAssistantError("Panel must be disarmed to change its configuration")
    with pytest.raises(_HomeAssistantError, match="disarmed"):
        asyncio.run(select.async_select_option("Melody-Chime"))
    assert select.current_option == "Chime OFF"
    world.manager.set_error = RuntimeError("secret detail 1234")
    with pytest.raises(_HomeAssistantError) as caught:
        asyncio.run(select.async_select_option("Melody-Chime"))
    assert "1234" not in str(caught.value) and "RuntimeError" in str(caught.value)
    assert select.current_option == "Chime OFF"


def test_no_entity_for_a_multi_byte_setting(world, smap):
    _started(world, rf_class=1)  # a motion detector: the only class with a BYTES setting
    assert not [e for e in world.entities() if e.unique_id == "visonic_z01_cfg_disarm_activity"]
    activity = smap.zone("EE_DETECTOR_MOTION_DISARM_ACTIVITY", 1)
    assert activity.type == "BYTES"
    assert world.module.classify(activity, smap) == world.module.REASON_BYTES
    assert "byte order unverified" in world.module.REASON_BYTES
    assert world.module.zone_entity_desc(activity) is None


def test_abort_and_cancel_time_name_their_standard(world, smap):
    module = world.module
    for key, name in (("EE_ABORT_TIME", "Abort time (EN 50131)"), ("EE_ALARM_CANCEL_TIME", "Alarm cancel time (EN 50131)")):
        setting = smap.get(key)
        assert setting.path[-1] == "OTHERS SETUP"  # the EN-50131 copy; DD243 / BS8243 sit beside it
        desc = module.classify(setting, smap)
        assert desc.name == name and desc.slug in ("abort_time", "alarm_cancel_time")  # unique_ids kept
    names = [module.classify(s, smap) for s in smap if s.device is None]
    names = [d.name.casefold() for d in names if isinstance(d, module.EntityDesc)]
    assert len(names) == len(set(names))  # no panel entity name repeats


def test_switch_state_and_write(world):
    _started(world)
    switch = world.add_to_hass(world.by_uid("visonic_z01_cfg_alarm_led"))
    setting = switch._setting
    assert setting.base == "EE_DETECTOR_CONTACT_ALARM_LED"
    assert switch.is_on is None and not switch.available
    world.manager.values[id(setting)] = 1
    world.manager.notify()
    assert switch.available and switch.is_on is True
    asyncio.run(switch.async_turn_off())
    assert world.manager.set_calls == [(setting, 0)] and switch.is_on is False
    asyncio.run(switch.async_turn_on())
    assert world.manager.set_calls[-1] == (setting, 1) and switch.is_on is True
    world.manager.values[id(setting)] = 255
    world.manager.notify()
    assert switch.available and switch.is_on is None


def test_availability(world):
    _started(world)
    select = world.add_to_hass(world.by_uid("visonic_z01_cfg_chime"))
    panel = world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    world.manager.values[id(select._setting)] = 1
    world.manager.values[id(panel._setting)] = 3
    world.manager.notify()
    assert select.available and panel.available and panel.current_option == "MAX"

    world.coordinator.set_zones([1], connected=False)
    world.coordinator.fire()
    assert not select.available and not panel.available
    world.coordinator.set_zones([1])
    world.coordinator.fire()
    assert select.available and panel.available

    world.manager.enrol(1, 1)  # a different device class now sits on the zone
    world.manager.notify()
    assert not select.available and panel.available
    world.manager.enrol(1, 41)
    world.manager.notify()
    assert select.available

    world.coordinator.set_zones([])  # zone removed
    world.coordinator.fire()
    assert not select.available and panel.available

    world.coordinator.data = None  # integration stopping
    world.coordinator.fire()
    assert not panel.available


def test_entity_never_exposes_the_service_target_attributes(world):
    _started(world)
    for entity in world.entities():
        assert getattr(entity, "extra_state_attributes", None) is None


def test_removal_unregisters_everything(world):
    _started(world)
    discovery = (len(world.coordinator.listeners), len(world.manager.listeners))
    select = world.add_to_hass(world.by_uid("visonic_z01_cfg_chime"))
    assert world.manager.interest == [select._setting]
    assert (len(world.coordinator.listeners), len(world.manager.listeners)) == (discovery[0] + 1, discovery[1] + 1)
    world.remove_from_hass(select)
    assert world.manager.interest == []
    assert (len(world.coordinator.listeners), len(world.manager.listeners)) == discovery


# -------------------------------------------------------------------------- follow-up refresh


def test_follow_up_refresh_reads_new_entities_once(world):
    _started(world)
    world.add_to_hass(world.by_uid("visonic_z01_cfg_alarm_led"))
    world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    assert len(world.later.pending) == 1  # one debounced timer for the whole entry
    assert world.later.pending[0][0] == world.module.FOLLOW_UP_REFRESH_DELAY
    assert world.later.fire() == 1
    assert world.manager.refresh_calls == ["enabled"]
    assert world.later.pending == []


def test_follow_up_refresh_is_skipped_when_values_arrived(world):
    _started(world)
    entity = world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    world.manager.values[id(entity._setting)] = 2
    world.manager.notify()
    assert world.later.fire() == 1
    assert world.manager.refresh_calls == []


def test_no_follow_up_for_an_entity_that_already_has_a_value(world):
    _started(world)
    entity = world.by_uid("visonic_z01_cfg_chime")
    world.manager.values[id(entity._setting)] = 1
    world.add_to_hass(entity)
    assert world.later.pending == []
    assert entity.available and entity.current_option == "Melody-Chime"


def test_follow_up_refresh_failure_is_contained(world):
    _started(world)
    world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))

    async def boom(scope="enabled"):
        raise _HomeAssistantError("Panel is not connected")

    world.manager.async_refresh = boom
    assert world.later.fire() == 1  # must not raise

    world.add_to_hass(world.by_uid("visonic_alarm_cfg_voice_volume"))

    async def worse(scope="enabled"):
        raise RuntimeError("unexpected")

    world.manager.async_refresh = worse
    assert world.later.fire() == 1


def test_follow_up_refresh_retries_then_gives_up(world):
    _started(world)
    world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    attempts = []

    async def armed(scope="enabled"):
        attempts.append(scope)
        raise _HomeAssistantError("The panel must be disarmed for this")

    world.manager.async_refresh = armed
    module = world.module
    for attempt in range(1, module.FOLLOW_UP_ATTEMPTS):
        assert world.later.fire() == 1
        assert len(attempts) == attempt
        assert [delay for delay, _ in world.later.pending] == [module.FOLLOW_UP_RETRY_DELAY]
    assert world.later.fire() == 1  # the last attempt
    assert len(attempts) == module.FOLLOW_UP_ATTEMPTS
    assert world.later.pending == []  # given up: the refresh button is the way now


def test_follow_up_retry_succeeds_once_the_panel_allows_it(world):
    _started(world)
    world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    real = world.manager.async_refresh

    async def armed(scope="enabled"):
        raise _HomeAssistantError("The panel must be disarmed for this")

    world.manager.async_refresh = armed
    assert world.later.fire() == 1
    world.manager.async_refresh = real
    assert world.later.fire() == 1
    assert world.manager.refresh_calls == ["enabled"]
    assert world.later.pending == []


def test_unload_cancels_a_pending_follow_up(world):
    _started(world)
    world.add_to_hass(world.by_uid("visonic_alarm_cfg_chime_volume"))
    assert len(world.later.pending) == 1
    for func in reversed(world.entry.unload):
        func()
    assert world.later.pending == []


# ----------------------------------------------------------------------- opt-in (review 3A-1)


def test_panel_configuration_off_creates_nothing(world):
    world.entry.options = {}
    world.setup()
    world.start([1, 2], 41)
    assert world.manager_requests == 0 and world.entities() == []
    assert world.coordinator.listeners == {} and world.manager.listeners == []
    assert [signal for signal, _ in DISPATCH] == ["config_entry_changed"]  # only the option is followed


def _option_changed(world, options, change="updated"):
    world.entry.options = options
    for signal, target in list(DISPATCH):
        target(world.module.ConfigEntryChange(change), world.entry)


def test_switching_the_option_reloads_the_entry_once(world):
    world.entry.options = {}
    world.setup()
    _option_changed(world, {"image_single_frame": True})  # another option: nothing to do
    assert world.hass.config_entries.reloads == []
    _option_changed(world, {"panel_config": True}, change="added")
    assert world.hass.config_entries.reloads == []
    world.entry.state = world.module.ConfigEntryState.NOT_LOADED
    _option_changed(world, {"panel_config": True})
    assert world.hass.config_entries.reloads == []
    world.entry.state = world.module.ConfigEntryState.LOADED
    _option_changed(world, {"panel_config": True})
    _option_changed(world, {"panel_config": True, "x": 1})
    assert world.hass.config_entries.reloads == ["entry1"]


def test_switching_it_off_reloads_too(world):
    world.setup()
    assert world.manager_requests > 0
    _option_changed(world, {"panel_config": False})
    assert world.hass.config_entries.reloads == ["entry1"]
    for func in reversed(world.entry.unload):
        func()
    assert DISPATCH == []


def test_class_change_keeps_the_registry_entries_the_new_class_still_has(world):
    """Review loop 1: only settings the new class lacks leave the registry (user choices stay)."""
    world.setup("select", "switch")
    world.panel_device()
    world.zone_device(7)
    world.coordinator.set_zones([7])
    world.manager.enrol(7, 41)
    world.manager.ready = True
    world.manager.notify()
    old = {e.unique_id: e for e in world.entities() if e.unique_id.startswith("visonic_z07")}
    _register(world, "select")
    _register(world, "switch")
    for entity in old.values():
        world.add_to_hass(entity)  # the user enabled them; they are live
    world.manager.enrol(7, 45)
    world.manager.notify()
    world.later.fire()
    new = {e.unique_id: e for e in world.entities() if e.unique_id.startswith("visonic_z07") and e not in old.values()}
    assert new and all(e._rf_class == 45 for e in new.values())
    kept, dropped = set(old) & set(new), set(old) - set(new)
    assert kept and dropped, "pick two classes that share some settings and not others"
    domain = {uid: ("switch" if e in world.entities("switch") else "select") for uid, e in old.items()}
    assert sorted(world.hass.entity_registry.removed) == sorted(f"{domain[u]}.{u}" for u in dropped)
    for uid in kept:
        assert world.hass.entity_registry.async_get_entity_id(domain[uid], "visonic", uid) == f"{domain[uid]}.{uid}"
        assert old[uid].removed_objects == 1  # the old object left the state machine for the new one
        assert new[uid]._setting is not old[uid]._setting or new[uid]._rf_class != old[uid]._rf_class
    assert all(not hasattr(old[u], "removed_objects") for u in dropped)  # the registry removal takes those


def test_switched_off_keeps_the_configuration_entities_registered(world):
    """Review loop 4: with the option off the entities stay in the registry (ids, names and
    enable choices intact), so turning it on again reuses them."""
    registry = world.hass.entity_registry
    registry.entries[("select", "visonic", "visonic_z01_cfg_chime")] = "select.z01_chime"
    registry.entries[("button", "visonic", "visonic_alarm_cfg_refresh")] = "button.refresh"
    world.entry.options = {}
    world.setup()
    assert registry.removed == [] and len(registry.entries) == 2
