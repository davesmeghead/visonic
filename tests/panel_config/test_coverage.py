"""Every panel setting is exposed: an entity, or excluded on purpose with a reason.

Walks the whole shipped settings map through ``entities.classify`` (the function discovery
uses) and then runs discovery for a panel with every device class, keypad, siren, keyfob and
pendant present, to check that what ``classify`` promises is what discovery creates.

Rules checked here:

* every entry with show=true that is not sensitive is an entity description or has a reason
  from the fixed list in entities.py; nothing sensitive is ever an entity;
* free-form values (phones, e-mails, IP addresses, account numbers, times, codes) never are;
* entities are selects or switches only, and a switch's on value reads on / enable;
* unique_ids are unique; device ones keep a letters-and-underscores suffix (pruned with their
  device), panel ones never match the integration's pruning pattern;
* names do not repeat on one device;
* an entity registers its setting for reading only once it is added (enabled).

Run with:  python3 -m pytest tests/panel_config/test_coverage.py -q
"""

import ast
import collections
import re
import types

import pytest
from test_entities_static import PRUNE_ANY, REPO, _World, loaded, naming, smap  # noqa: F401  fixtures

FREE_FORM = {"STRING", "PHONE", "IP_STRING", "ACCOUNT", "TIME", "CODE", "CODE_HEX", "PIN"}
# (pyvisonic device_type, settings map kind, identifier prefix the integration gives it)
DEVICES = (("KEYPAD_TWO_WAY", "keypad", "kp"), ("SIREN", "siren", "s"), ("KEYFOB", "keyfob", "kf"), ("PANIC_BUTTON", "pendant", "du"))


def _reasons(module):
    return {
        module.REASON_SENSITIVE,
        module.REASON_HIDDEN,
        module.REASON_DUPLICATE,
        module.REASON_FREE_FORM,
        module.REASON_RANGE,
        module.REASON_RECORD,
        module.REASON_PARTITION,
        module.REASON_KIND,
        module.REASON_BYTES,
        *module.EXCLUDED.values(),
    }


def test_every_shown_setting_is_an_entity_or_excluded_with_a_reason(loaded, smap):
    module, _ = loaded
    reasons = _reasons(module)
    counts = collections.Counter()
    for setting in smap.settings:
        got = module.classify(setting, smap)
        if isinstance(got, str):
            assert got in reasons, (setting.key, got)
            counts[got] += 1
        else:
            assert isinstance(got, module.EntityDesc), setting.key
            assert setting.show and not setting.sensitive, setting.key
            assert got.platform in ("select", "switch"), setting.key
            assert naming.is_slug(got.slug), (setting.key, got.slug)
            assert got.name, setting.key
            counts["entity"] += 1
    assert sum(counts.values()) == len(smap.settings)
    # the explicit list names only keys the map has, each with a reason
    bases = {"".join(s.base.split()) for s in smap.settings}
    for key, reason in module.EXCLUDED.items():
        assert key in bases, key
        assert reason and reason[0].islower()
    assert counts["entity"] > 2900
    for key in module.EXCLUDED:  # no other rule hides an explicit exclusion
        for setting in smap.settings:
            if "".join(setting.base.split()) == key and setting.show and not setting.sensitive:
                assert module.classify(setting, smap) == module.EXCLUDED[key], key
    partition = [s for s in smap.settings if module.classify(s, smap) == module.REASON_PARTITION]
    assert all(s.type == "BITS" and s.bits == 1 for s in partition)
    assert not isinstance(module.classify(smap.get("EE_SCREEN_SAVER_PARTITION"), smap), str)


def test_nothing_sensitive_or_free_form_is_an_entity(loaded, smap):
    module, _ = loaded
    for setting in smap.settings:
        got = module.classify(setting, smap)
        if setting.sensitive or smap.is_sensitive(setting.addr, setting.nbytes):
            assert got == module.REASON_SENSITIVE, setting.key
        elif setting.type in FREE_FORM:
            assert isinstance(got, str), setting.key
            if setting.show and not setting.sensitive:
                assert got == module.REASON_FREE_FORM, setting.key


def test_duplicated_keys_only_bind_the_first_entry(loaded, smap):
    module, _ = loaded
    for key in smap.duplicate_keys():
        first, *rest = smap.get_all(key)
        assert not isinstance(module.classify(first, smap), str)
        for other in rest:
            assert module.classify(other, smap) == module.REASON_DUPLICATE


def test_switch_polarity(loaded, smap):
    """A switch's on value is the option that reads on / enable, never the other way round."""
    module, _ = loaded
    on = re.compile(r"\b(on|enabled?|active)\b", re.IGNORECASE)
    off = re.compile(r"\b(off|disabled?|not active)\b", re.IGNORECASE)
    seen = 0
    for setting in smap.settings:
        got = module.classify(setting, smap)
        if isinstance(got, str) or got.platform != "switch":
            continue
        seen += 1
        assert set(setting.options) == {got.on_value, got.off_value}, setting.key
        assert on.search(setting.options[got.on_value]), (setting.key, setting.options)
        assert not off.search(setting.options[got.on_value]), (setting.key, setting.options)
        assert off.search(setting.options[got.off_value]), (setting.key, setting.options)
    assert seen > 100


def test_panel_names_and_slugs_do_not_repeat(loaded, smap):
    module, _ = loaded
    descs = [d for s in smap.settings if s.device is None and not isinstance(d := module.classify(s, smap), str)]
    names = [d.name.casefold() for d in descs]
    slugs = [d.slug for d in descs]
    assert len(set(names)) == len(names), [n for n, c in collections.Counter(names).items() if c > 1]
    assert len(set(slugs)) == len(slugs)
    by_key = {s.key: module.classify(s, smap) for s in smap.settings if s.device is None}
    assert by_key["EE_BS8243_ENTRY_DLY_1"].name == "BS8243 SETUP Entry Delay 1"
    assert by_key["EE_ENTRY_DELAY1"].name == "Entry delay 1"  # curated, deployed


def test_device_prefix_matches_the_integration(loaded):
    """entities._DEVICE_PREFIX is a copy of platform_manager.create_device_type's table."""
    source = (REPO / "custom_components" / "visonic" / "platform_manager.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_device_type")
    table = next(n.value for n in ast.walk(func) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Dict))
    module, _ = loaded
    assert ast.literal_eval(table) == module._DEVICE_PREFIX
    assert 'return "DU"' in ast.get_source_segment(source, func)
    assert module.device_prefix("KEYPAD_TWO_WAY") == "KP" and module.device_prefix("SIREN") == "S"


@pytest.fixture
def full_world(loaded, smap):
    """Every zone class on 64 zones, and every keypad, siren, keyfob and pendant slot of the map."""
    module, later = loaded
    world = _World(module, later, smap)
    world.setup("select", "switch")
    classes = sorted(smap.rf_classes_by_kind["zone"])
    zones = list(range(1, 65))
    world.panel_device()
    for zone in zones:
        world.zone_device(zone)
        world.manager.enrol(zone, classes[(zone - 1) % len(classes)])
    world.coordinator.set_zones(zones)
    devices = {}
    for device_type, kind, prefix in DEVICES:
        for number in smap.device_numbers(kind):
            devices[f"{device_type.lower()}_{number}"] = types.SimpleNamespace(id=number, device_type=device_type)
            world.hass.device_registry.identifiers.add(("visonic", f"visonic_{prefix}{number:02d}"))
    world.coordinator.data.device = devices
    world.manager.ready = True
    world.manager.notify()
    return world


def test_discovery_creates_what_classify_promises(full_world, loaded, smap):
    module, _ = loaded
    world = full_world
    made = collections.Counter(id(e._setting) for e in world.entities())
    assert max(made.values()) == 1  # one entity per setting
    by_id = {id(s): s for s in smap.settings}
    entity_settings = [by_id[i] for i in made]

    # panel and device settings: exactly the classified ones
    promised = {
        id(s)
        for s in smap.settings
        if s.kind != "zone" and not isinstance(module.classify(s, smap), str)
    }
    created = {id(s) for s in entity_settings if s.kind != "zone"}
    assert created == promised

    # zone settings: every classified base key shows up on the zones whose class it applies to
    zone_promised = {s.base for s in smap.settings if s.kind == "zone" and not isinstance(module.classify(s, smap), str)}
    zone_created = {s.base for s in entity_settings if s.kind == "zone"}
    assert zone_created == zone_promised


def test_unique_ids_names_and_attachment(full_world):
    world = full_world
    uids = [e.unique_id for e in world.entities()]
    assert len(uids) == len(set(uids))
    per_device = collections.defaultdict(list)
    for entity in world.entities():
        (identifier,) = [i for _, i in entity.device_info.fields["identifiers"]]
        per_device[identifier].append(entity.name.casefold())
        uid = entity.unique_id
        kind = entity._setting.kind
        if kind is None:
            assert identifier == "Visonic Alarm"
            assert not PRUNE_ANY.fullmatch(uid), uid
        else:
            prefix = f"{identifier}_cfg_"
            assert uid.startswith(prefix)
            assert naming.is_slug(uid[len(prefix):]), uid
            want = {k: p for _, k, p in DEVICES} | {"zone": "z"}
            assert identifier == f"visonic_{want[kind]}{entity._setting.number:02d}", uid
            if kind != "siren":  # the integration's pattern has no siren prefix; a removed
                assert PRUNE_ANY.fullmatch(uid), uid  # siren's device takes its entities along
        if kind in ("keypad", "siren", "keyfob", "pendant"):
            assert entity.enabled_default is False
    for identifier, names in per_device.items():
        assert len(names) == len(set(names)), (identifier, [n for n, c in collections.Counter(names).items() if c > 1])


def test_disabled_entities_cause_no_reads_until_added(full_world):
    world = full_world
    assert world.manager.interest == []  # created, not added: nothing registered
    entity = next(e for e in world.entities() if e._setting.kind == "keypad")
    world.add_to_hass(entity)
    assert world.manager.interest == [entity._setting]


def test_device_entities_follow_the_device(full_world):
    world = full_world
    entity = world.add_to_hass(next(e for e in world.entities() if e.unique_id.startswith("visonic_kp03_")))
    world.manager.values[id(entity._setting)] = 1
    world.manager.notify()
    assert entity.available
    gone = world.coordinator.data.device.pop("keypad_two_way_3")
    world.coordinator.fire()
    assert not entity.available
    before = {e.unique_id for e in world.entities()}
    world.coordinator.data.device["keypad_two_way_3"] = gone  # enrolled again: fresh entities
    world.coordinator.fire()
    again = [e for e in world.entities() if e.unique_id.startswith("visonic_kp03_")]
    assert len(again) == 2 * len([u for u in before if u.startswith("visonic_kp03_")])


def test_known_devices_only(loaded, smap):
    module, later = loaded
    world = _World(module, later, smap)
    world.setup("select", "switch")
    world.start([])
    world.coordinator.data.device = {
        "keypad_two_way_1": types.SimpleNamespace(id=1, device_type="KEYPAD_TWO_WAY"),
        "siren_1": types.SimpleNamespace(id=1, device_type="SIREN"),
        "keyfob_40": types.SimpleNamespace(id=40, device_type="KEYFOB"),  # beyond the map: ignored
        "proxtag_1": types.SimpleNamespace(id=1, device_type="PROXTAG"),  # not in the map
    }
    world.coordinator.fire()
    assert not [e for e in world.entities() if e._setting.kind]  # no HA device yet
    world.hass.device_registry.identifiers |= {("visonic", "visonic_kp01"), ("visonic", "visonic_kf40")}
    world.coordinator.fire()
    kinds = {(e._setting.kind, e._setting.number) for e in world.entities() if e._setting.kind}
    assert kinds == {("keypad", 1)}
