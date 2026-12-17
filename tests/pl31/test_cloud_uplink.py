"""cloud_uplink.py: option validation, start/stop of the bridge, message id persistence, entities.

Home Assistant is not installed for these tests. Small stand-ins for the names cloud_uplink.py
imports go into sys.modules for this module only, and the integration directory is registered
as a throwaway package so cloud_uplink.py loads without the integration's __init__.py. The
bridge talks to local fake ESP and cloud servers on 127.0.0.1. No key here is a real one.
"""

import ast
import asyncio
import contextlib
import enum
import importlib
import json
import logging
import pathlib
import re
import sys
import types

import pytest

from pl31.codec import VIS_ACK, PANEL_ACK, Pl31Reassembler, build_frame

REPO = pathlib.Path(__file__).resolve().parents[2]
INTEGRATION = REPO / "custom_components" / "visonic"
PKG = "_visonic_cloud_uplink_under_test"
FAKE_KEY = "00112233445566778899aabbccddeeff"  # tests only

# ------------------------------------------------------------------ Home Assistant stand-ins


class FakeStore:
    """homeassistant.helpers.storage.Store, in memory and shared by key."""

    data: dict = {}
    saves = 0

    def __init__(self, hass, version, key, private=False, **_):
        self.key = key
        self.private = private

    async def async_load(self):
        return FakeStore.data.get(self.key)

    async def async_save(self, data):
        FakeStore.saves += 1
        FakeStore.data[self.key] = data

    def async_delay_save(self, data_func, delay=0):
        FakeStore.data[self.key] = data_func()

    async def async_remove(self):
        FakeStore.data.pop(self.key, None)


class FakeRegistry:
    def __init__(self):
        self.entities = {}
        self.removed = []

    def async_get_entity_id(self, platform, domain, unique_id):
        return self.entities.get((platform, domain, unique_id))

    def async_remove(self, entity_id):
        self.removed.append(entity_id)


REGISTRY = FakeRegistry()
DISPATCHED = []
CONNECTED = []  # (signal, target) from async_dispatcher_connect


class ConfigEntryChange(enum.StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    UPDATED = "updated"


class ConfigEntryState(enum.Enum):
    LOADED = "loaded"
    SETUP_IN_PROGRESS = "setup_in_progress"
    UNLOAD_IN_PROGRESS = "unload_in_progress"
    NOT_LOADED = "not_loaded"


def _connect(hass, signal, target):
    CONNECTED.append((signal, target))
    return lambda: CONNECTED.remove((signal, target)) if (signal, target) in CONNECTED else None


def _stub_modules():
    mods = {}

    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        mods[name] = m
        return m

    class Platform(enum.StrEnum):
        ALARM_CONTROL_PANEL = "alarm_control_panel"
        BINARY_SENSOR = "binary_sensor"
        BUTTON = "button"
        EVENT = "event"
        IMAGE = "image"
        SELECT = "select"
        SENSOR = "sensor"
        SIREN = "siren"
        SWITCH = "switch"

    class AlarmControlPanelState(enum.StrEnum):
        DISARMED = "disarmed"
        ARMED_HOME = "armed_home"
        ARMED_AWAY = "armed_away"
        ARMED_NIGHT = "armed_night"
        ARMED_VACATION = "armed_vacation"
        ARMED_CUSTOM_BYPASS = "armed_custom_bypass"
        ARMING = "arming"
        DISARMING = "disarming"
        PENDING = "pending"
        TRIGGERED = "triggered"

    mod("homeassistant")
    mod("homeassistant.const", Platform=Platform, CONF_HOST="host", CONF_PORT="port", CONF_TYPE="type",
        EVENT_HOMEASSISTANT_STOP="homeassistant_stop")
    mod("homeassistant.config_entries", ConfigEntry=object, ConfigEntryChange=ConfigEntryChange,
        ConfigEntryState=ConfigEntryState, SIGNAL_CONFIG_ENTRY_CHANGED="config_entry_changed")
    mod("homeassistant.core", Event=object, HomeAssistant=object, callback=lambda f: f)
    mod("homeassistant.helpers")
    mod("homeassistant.helpers.entity_registry", async_get=lambda hass: REGISTRY)
    mod("homeassistant.helpers.dispatcher", async_dispatcher_send=lambda hass, signal, *a: DISPATCHED.append((signal, *a)),
        async_dispatcher_connect=_connect)
    mod("homeassistant.helpers.storage", Store=FakeStore)
    mod("homeassistant.util", slugify=lambda s: re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_"))
    mod("homeassistant.components")
    mod("homeassistant.components.alarm_control_panel")
    mod("homeassistant.components.alarm_control_panel.const", AlarmControlPanelState=AlarmControlPanelState)
    pkg = mod(PKG)
    pkg.__path__ = [str(INTEGRATION)]
    return mods


@pytest.fixture(scope="module")
def cu():
    """cloud_uplink.py loaded against the stand-ins; sys.modules is restored afterwards."""
    saved = dict(sys.modules)
    sys.modules.update(_stub_modules())
    try:
        yield importlib.import_module(f"{PKG}.cloud_uplink")
    finally:
        for name in list(sys.modules):
            if name not in saved:
                del sys.modules[name]
        sys.modules.update(saved)


class FakeBus:
    def __init__(self):
        self.once = []
        self.listeners = []

    def async_listen_once(self, event, cb):
        self.once.append((event, cb))
        return lambda: None

    def async_listen(self, event, cb):
        self.listeners.append((event, cb))
        return lambda: self.listeners.remove((event, cb))


class FakeHass:
    def __init__(self):
        self.bus = FakeBus()
        self.tasks = []

    def async_create_task(self, coro, name=None, eager_start=True):
        t = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(t)
        return t


class FakeEntry:
    def __init__(self, data, options, entry_id="entry1"):
        self.data = data
        self.options = options
        self.entry_id = entry_id
        self.update_listeners = []
        self.on_unload = []
        self.state = ConfigEntryState.LOADED

    def async_create_background_task(self, hass, coro, name, eager_start=True):
        return asyncio.get_running_loop().create_task(coro, name=name)

    def add_update_listener(self, listener):
        self.update_listeners.append(listener)
        return lambda: self.update_listeners.remove(listener)

    def async_on_unload(self, func):
        self.on_unload.append(func)


# ------------------------------------------------------------------ local fake ESP and cloud


async def _servers():
    esp_clients, cloud_frames, conn, ev = [], [], {}, asyncio.Event()

    async def esp(r, w):
        esp_clients.append(w)
        await r.read()

    async def cloud(r, w):
        conn["w"] = w
        reasm = Pl31Reassembler()
        while data := await r.read(4096):
            for f in reasm.feed(data):
                cloud_frames.append(f)
                ev.set()

    esp_srv = await asyncio.start_server(esp, "127.0.0.1", 0)
    cloud_srv = await asyncio.start_server(cloud, "127.0.0.1", 0)

    async def wait(n, timeout=5):
        async def _w():
            while len(cloud_frames) < n:
                ev.clear()
                await ev.wait()

        await asyncio.wait_for(_w(), timeout)

    return esp_srv, cloud_srv, cloud_frames, wait, conn


def _options(cu, cloud_port, **over):
    o = {
        cu.CONF_CLOUD_UPLINK: True,
        cu.CONF_CLOUD_UPLINK_PANEL_ID: "1A2B3C",
        cu.CONF_CLOUD_UPLINK_HOST: "127.0.0.1",
        cu.CONF_CLOUD_UPLINK_PORT: float(cloud_port),
        cu.CONF_CLOUD_UPLINK_BACKOFF: 1.0,
        cu.CONF_CLOUD_UPLINK_BACKOFF_MAX: 1.0,
    }
    o.update(over)
    return o


def _entry(esp_port, options, entry_id="entry1", dtype="ethernet"):
    return FakeEntry({"type": dtype, "host": "127.0.0.1", "port": str(esp_port)}, options, entry_id)


async def _entry_changed(hass, entry, change=ConfigEntryChange.UPDATED):
    """What async_update_entry (and every entry state change) dispatches."""
    for signal, target in list(CONNECTED):
        if signal == "config_entry_changed":
            target(change, entry)
    await asyncio.gather(*hass.tasks)


@pytest.fixture(autouse=True)
def _reset(cu, monkeypatch):
    FakeStore.data, FakeStore.saves = {}, 0
    REGISTRY.entities.clear()
    REGISTRY.removed.clear()
    DISPATCHED.clear()
    CONNECTED.clear()
    monkeypatch.setattr(cu, "RESUME_DELAY", 0.05)


# ------------------------------------------------------------------ validation


def test_defaults_and_names(cu):
    assert cu.cloud_uplink_settings({}) == dict(cu.DEFAULTS)
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK] is False
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK_ALLOW_ARM] is False
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK_ENCRYPTION] is False
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK_ALLOW_DOWNLOAD] is True
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK_ALLOW_WRITE] is False  # cloud writes are opt-in
    assert cu.DEFAULTS[cu.CONF_CLOUD_UPLINK_BACKOFF_MAX] == 300  # the cloud closes sessions often: no 10 s redial storm
    assert cu.validate_cloud_uplink({}) == {}  # off by default, nothing to check


def test_schema_defaults_and_translations_match(cu):
    """create_schema.py (needs Home Assistant) must offer the same fields and defaults as DEFAULTS."""
    src = (INTEGRATION / "create_schema.py").read_text()
    const = importlib.import_module(f"{PKG}.const")
    names = {getattr(const, n): n for n in dir(const) if n.startswith("CONF_CLOUD_UPLINK")}
    form = re.search(r"FORM_PARAM16: \[(.*?)\],\n", src, re.S).group(1)
    assert [names[k] for k in cu.DEFAULTS] == [x.strip() for x in form.split(",") if x.strip()]
    consts = {"DEFAULT_CLOUD_UPLINK_HOST": const.DEFAULT_CLOUD_UPLINK_HOST, "DEFAULT_CLOUD_UPLINK_PORT": const.DEFAULT_CLOUD_UPLINK_PORT}
    schema_defaults = {}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Name) and k.id.startswith("CONF_CLOUD_UPLINK") and isinstance(v, ast.Call):
                    kw = next(x.value for x in v.keywords if x.arg == "default")
                    schema_defaults[k.id] = consts[kw.id] if isinstance(kw, ast.Name) else ast.literal_eval(kw)
    assert schema_defaults == {names[k]: v for k, v in cu.DEFAULTS.items()}
    en = json.loads((INTEGRATION / "translations" / "en.json").read_text())
    labels = en["options"]["step"]["parameters16"]["data"]
    assert set(labels) == set(cu.DEFAULTS)
    for err in (const.TRANSLATE_ERROR_UPLINK_PANEL_ID, const.TRANSLATE_ERROR_UPLINK_AES_KEY, const.TRANSLATE_ERROR_UPLINK_SETTING):
        assert err in en["options"]["error"]
    assert set(en["entity"]["sensor"]["cloud_uplink_state"]["state"]) == set(cu.UPLINK_STATES)
    assert "cloud_uplink_connected" in en["entity"]["binary_sensor"]


def test_valid_settings(cu):
    assert cu.validate_cloud_uplink(_options(cu, 5001)) == {}
    assert cu.validate_cloud_uplink(_options(cu, 5001, cloud_uplink_encryption=True, cloud_uplink_aes_key="ab" * 24)) == {}
    assert cu.validate_cloud_uplink(_options(cu, 5001, cloud_uplink_update_url="https://example.invalid/scripts/update.php")) == {}


@pytest.mark.parametrize(
    ("over", "field", "err"),
    [
        ({"cloud_uplink_panel_id": ""}, "cloud_uplink_panel_id", "uplink_panel_id_invalid"),
        ({"cloud_uplink_panel_id": "148E1"}, "cloud_uplink_panel_id", "uplink_panel_id_invalid"),
        ({"cloud_uplink_panel_id": "1A2B3CA"}, "cloud_uplink_panel_id", "uplink_panel_id_invalid"),
        ({"cloud_uplink_panel_id": "GGGGGG"}, "cloud_uplink_panel_id", "uplink_panel_id_invalid"),
        ({"cloud_uplink_host": ""}, "cloud_uplink_host", "uplink_setting_invalid"),
        ({"cloud_uplink_host": "a b"}, "cloud_uplink_host", "uplink_setting_invalid"),
        ({"cloud_uplink_port": 0}, "cloud_uplink_port", "uplink_setting_invalid"),
        ({"cloud_uplink_port": 65536}, "cloud_uplink_port", "uplink_setting_invalid"),
        ({"cloud_uplink_port": 5001.5}, "cloud_uplink_port", "uplink_setting_invalid"),
        ({"cloud_uplink_port": "x"}, "cloud_uplink_port", "uplink_setting_invalid"),
        ({"cloud_uplink_update_url": "ftp://x"}, "cloud_uplink_update_url", "uplink_setting_invalid"),
        ({"cloud_uplink_keepalive": -1}, "cloud_uplink_keepalive", "uplink_setting_invalid"),
        ({"cloud_uplink_start_id": 0}, "cloud_uplink_start_id", "uplink_setting_invalid"),
        ({"cloud_uplink_start_id": 10000}, "cloud_uplink_start_id", "uplink_setting_invalid"),
        ({"cloud_uplink_backoff": 0}, "cloud_uplink_backoff", "uplink_setting_invalid"),
        ({"cloud_uplink_backoff": 20, "cloud_uplink_backoff_max": 10}, "cloud_uplink_backoff_max", "uplink_setting_invalid"),
        ({"cloud_uplink_window": 0.2}, "cloud_uplink_window", "uplink_setting_invalid"),
        ({"cloud_uplink_window": 40, "cloud_uplink_max_window": 30}, "cloud_uplink_max_window", "uplink_setting_invalid"),
        ({"cloud_uplink_encryption": True}, "cloud_uplink_aes_key", "uplink_aes_key_invalid"),
        ({"cloud_uplink_encryption": True, "cloud_uplink_aes_key": "ab" * 15}, "cloud_uplink_aes_key", "uplink_aes_key_invalid"),
        ({"cloud_uplink_encryption": True, "cloud_uplink_aes_key": "xy" * 16}, "cloud_uplink_aes_key", "uplink_aes_key_invalid"),
    ],
)
def test_invalid_settings(cu, over, field, err):
    assert cu.validate_cloud_uplink(_options(cu, 5001, **over)) == {field: err}


def test_bad_key_is_ignored_while_encryption_is_off(cu):
    assert cu.validate_cloud_uplink(_options(cu, 5001, cloud_uplink_aes_key="nonsense")) == {}


def test_normalise_form_input(cu):
    out = cu.normalise_cloud_uplink_input({"cloud_uplink": True, "cloud_uplink_panel_id": " 1a2b3c ", "cloud_uplink_aes_key": "00 11\n22AA"})
    assert out["cloud_uplink_panel_id"] == "1A2B3C"
    assert out["cloud_uplink_aes_key"] == "001122aa"
    assert out["cloud_uplink_update_url"] == ""  # cleared fields are left out of the form result


# ------------------------------------------------------------------ start, stop, persistence


@pytest.mark.asyncio
async def test_start_stop_and_message_id_persistence(cu, caplog):
    caplog.set_level(logging.DEBUG)
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    hass = FakeHass()
    entry = _entry(esp_port, _options(cu, cloud_port))
    states = []
    try:
        up = cu.VisonicCloudUplink(hass, entry, "Visonic Alarm")
        up.async_add_listener(lambda: states.append(up.state))
        assert await up.async_start()
        assert up.running and DISPATCHED == [("visonic_entry1_add_cloud_uplink", up)]
        await wait(1)
        assert frames[0].type == "VIS-BBA" and frames[0].msg_id == 6000 and frames[0].panel_id == "1A2B3C"
        assert up.connected and up.state == "connected" and "connected" in states
        conn["w"].write(build_frame(VIS_ACK, 6000, "000000", "1A2B3C", PANEL_ACK))
        await conn["w"].drain()
        attrs = up.attributes
        assert attrs["last_message_id"] == 6000 and attrs["encrypted"] is False
        assert "host" not in attrs and "1A2B3C" not in json.dumps(attrs)
        assert FakeStore.data["visonic.cloud_uplink.entry1"] == {"last_msg_id": 6000}

        await up.async_stop()
        assert not up.running and up.state == "disconnected" and FakeStore.saves >= 1

        # stopped for good; a reload makes a new object, which continues after the saved id
        assert not await up.async_start()
        up2 = cu.VisonicCloudUplink(hass, entry, "Visonic Alarm")
        assert await up2.async_start()
        await wait(2)
        assert frames[1].msg_id == 6001
        await up2.async_stop()
        assert DISPATCHED == [("visonic_entry1_add_cloud_uplink", up), ("visonic_entry1_add_cloud_uplink", up2)]
        loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert any("panel id ****3C" in m for m in loud) and not [m for m in loud if "1a2b3c" in m.lower()]
    finally:
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_disabled_or_serial_does_not_start(cu):
    hass = FakeHass()
    up = cu.VisonicCloudUplink(hass, _entry(1, {}), "Visonic Alarm")
    assert not await up.async_start() and not up.running
    assert await cu.async_setup_cloud_uplink(hass, _entry(1, _options(cu, 1), dtype="serial"), "Visonic Alarm") is None
    assert DISPATCHED == []


@pytest.mark.asyncio
async def test_invalid_settings_do_not_start_and_do_not_log_the_key(cu, caplog):
    hass = FakeHass()
    bad = FAKE_KEY[:-2]
    up = cu.VisonicCloudUplink(hass, _entry(1, _options(cu, 1, cloud_uplink_encryption=True, cloud_uplink_aes_key=bad)), "x")
    assert not await up.async_start()
    assert "cloud_uplink_aes_key" in caplog.text and bad not in caplog.text


@pytest.mark.asyncio
async def test_missing_cryptography_does_not_start(cu, monkeypatch, caplog):
    def no_aes(key):
        raise ImportError("No module named 'cryptography'")

    monkeypatch.setattr(importlib.import_module(f"{PKG}.direct.pl31.dc09"), "AesCbc", no_aes)
    up = cu.VisonicCloudUplink(FakeHass(), _entry(1, _options(cu, 1, cloud_uplink_encryption=True, cloud_uplink_aes_key=FAKE_KEY)), "x")
    assert not await up.async_start() and not up.running
    assert "cryptography" in caplog.text and FAKE_KEY not in caplog.text


@pytest.mark.asyncio
async def test_unexpected_error_is_contained(cu, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("esp exploded")

    monkeypatch.setattr(importlib.import_module(f"{PKG}.direct.pl31.esp"), "EspStreamTransport", boom)
    up = cu.VisonicCloudUplink(FakeHass(), _entry(1, _options(cu, 1)), "x")
    assert await up.async_start() is False
    assert not up.running and "alarm integration is unaffected" in caplog.text


@pytest.mark.asyncio
async def test_encrypted_uplink_sends_starred_frames(cu, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    dc09 = importlib.import_module(f"{PKG}.direct.pl31.dc09")

    class Xor:
        def __init__(self, key):
            self.k = key[0] ^ 0x5A

        def encrypt(self, d):
            return bytes(b ^ self.k for b in d)

        decrypt = encrypt

    monkeypatch.setattr(dc09, "AesCbc", Xor)
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port, cloud_uplink_encryption=True, cloud_uplink_aes_key=FAKE_KEY)), "x")
    try:
        assert await up.async_start()
        await wait(1)
        assert frames[0].type == "*VIS-BBA"
        data, stamp = dc09.unseal(Xor(bytes.fromhex(FAKE_KEY)), frames[0].payload)
        assert data == bytes.fromhex("0d06f90a") and dc09.parse_timestamp(stamp) is not None
        assert up.attributes["encrypted"] is True
        assert up._uplink.download_cache_ttl == 3600  # repeat cloud download cycles come from cache
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()
    assert FAKE_KEY not in caplog.text and FAKE_KEY.upper() not in caplog.text


@pytest.mark.asyncio
async def test_options_update_restarts_only_on_uplink_changes(cu):
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    hass = FakeHass()
    entry = _entry(esp_port, _options(cu, cloud_port))
    try:
        up = await cu.async_setup_cloud_uplink(hass, entry, "Visonic Alarm")
        assert up is not None and up.running
        assert entry.update_listeners == [] and hass.bus.listeners[0][0] == "homeassistant_stop"
        await wait(1)
        session = up._session

        entry.options = dict(entry.options, unrelated_option=True)
        await _entry_changed(hass, entry)
        assert up._session is session  # not restarted

        entry.options = dict(entry.options, cloud_uplink_allow_arm=True)
        await _entry_changed(hass, entry)
        assert up.running and up._session is not session and up._uplink.allowed >= {"arm"}

        REGISTRY.entities[("binary_sensor", "visonic", "visonic_alarm_cloud_uplink_connected")] = "binary_sensor.cloud_connected"
        REGISTRY.entities[("sensor", "visonic", "visonic_alarm_cloud_uplink_state")] = "sensor.cloud_uplink_state"
        entry.options = dict(entry.options, cloud_uplink=False)
        await _entry_changed(hass, entry)
        assert not up.running
        assert REGISTRY.removed == ["binary_sensor.cloud_connected", "sensor.cloud_uplink_state"]

        entry.options = dict(entry.options, cloud_uplink=True)
        await _entry_changed(hass, entry)
        assert up.running
        assert len(DISPATCHED) == 2  # entities added again after being removed

        hass.bus.listeners[0][1](None)  # Home Assistant stopping
        await asyncio.gather(*hass.tasks)
        assert not up.running
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_failed_worker_is_restarted(cu, monkeypatch, caplog):
    monkeypatch.setattr(cu, "RESTART_DELAY", 0.05)
    runs = []
    session_mod = importlib.import_module(f"{PKG}.direct.pl31.session")
    real_run = session_mod.CloudSession.run

    async def flaky(self):
        runs.append(1)
        if len(runs) == 1:
            raise ValueError("boom")
        await real_run(self)

    monkeypatch.setattr(session_mod.CloudSession, "run", flaky)
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port)), "x")
    try:
        assert await up.async_start()
        await wait(1)
        assert len(runs) == 2 and "pl31-cloud failed: boom" in caplog.text
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_damaged_store_falls_back_to_configured_id(cu):
    FakeStore.data["visonic.cloud_uplink.e2"] = {"last_msg_id": "junk"}
    up = cu.VisonicCloudUplink(FakeHass(), _entry(1, {}, "e2"), "x")
    assert await up._async_start_id(6000) == 6000
    FakeStore.data["visonic.cloud_uplink.e2"] = {"last_msg_id": 9999}
    assert await up._async_start_id(6000) == 1
    await cu.async_remove_cloud_uplink_store(FakeHass(), _entry(1, {}, "e2"))
    assert "visonic.cloud_uplink.e2" not in FakeStore.data


def test_diagnostics_redacts_the_uplink_key_and_panel_id():
    tree = ast.parse((INTEGRATION / "diagnostics.py").read_text())
    redact = next(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "REDACT_ME" for t in node.targets)
    )
    names = {e.id for e in redact.elts}
    assert {"CONF_CLOUD_UPLINK_AES_KEY", "CONF_CLOUD_UPLINK_PANEL_ID", "CONF_CLOUD_UPLINK_UPDATE_URL"} <= names


def test_cleared_text_fields_have_no_schema_default(cu):
    """A schema default would put the stored URL or key back when the user clears the field."""
    tree = ast.parse((INTEGRATION / "create_schema.py").read_text())
    const = importlib.import_module(f"{PKG}.const")
    names = {getattr(const, n): n for n in dir(const) if n.startswith("CONF_CLOUD_UPLINK")}
    markers = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Name) and k.id.startswith("CONF_CLOUD_UPLINK") and isinstance(v, ast.Call):
                    markers[k.id] = next(x.value.id for x in v.keywords if x.arg == "marker")
    assert {names[k] for k in cu.TEXT_FIELDS} == {k for k, m in markers.items() if m == "opt_cleared"}


@pytest.mark.asyncio
async def test_concurrent_option_updates_leave_one_bridge(cu):
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    entry = _entry(esp_port, _options(cu, cloud_port))
    up = cu.VisonicCloudUplink(FakeHass(), entry, "x")
    started = []
    session_cls = importlib.import_module(f"{PKG}.direct.pl31.session").CloudSession
    real = session_cls.start

    def counting_start(self):
        started.append(self)
        return real(self)

    try:
        session_cls.start = counting_start
        assert await up.async_start()
        entry.options = dict(entry.options, cloud_uplink_backoff=2.0, cloud_uplink_backoff_max=2.0)
        await asyncio.gather(up.async_options_updated(), up.async_options_updated(), up.async_options_updated())
        assert up.running and len(started) == 2
        assert all(s._task is None for s in started[:-1]) and started[-1] is up._session
    finally:
        session_cls.start = real
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_new_message_ids_refresh_the_entities(cu, monkeypatch):
    up = cu.VisonicCloudUplink(FakeHass(), _entry(1, {}), "x")
    calls = []
    up.async_add_listener(lambda: calls.append(1))
    up._msg_id_used(5)
    up._msg_id_used(6)
    assert calls == [1]  # throttled
    monkeypatch.setattr(cu, "ATTRIBUTE_REFRESH", 0)
    up._msg_id_used(7)
    assert calls == [1, 1] and FakeStore.data["visonic.cloud_uplink.entry1"] == {"last_msg_id": 7}


def _bridge_tasks():
    return [t for t in asyncio.all_tasks() if t.get_name() in ("pl31-esp", "pl31-cloud") and not t.done()]


@pytest.mark.asyncio
async def test_options_update_queued_behind_unload_stop_does_not_restart(cu):
    """Review repro: an entry update queued on the lock while unloading must not start a new bridge."""
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    entry = _entry(esp_port, _options(cu, cloud_port))
    up = cu.VisonicCloudUplink(FakeHass(), entry, "Visonic Alarm")
    try:
        assert await up.async_start()
        await wait(1)
        stop = asyncio.create_task(up.async_stop())  # unload
        await asyncio.sleep(0)
        upd = asyncio.create_task(up.async_options_updated())  # queued on the lock
        await stop
        await upd
        assert not up.running and up._task is None
        assert not await up.async_start()  # closed for good: a reload makes a new object
        await asyncio.sleep(0.2)
        assert _bridge_tasks() == []
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_cancelled_supervisor_takes_its_workers_with_it(cu):
    """What _async_process_on_unload does to background tasks: no orphan pl31-esp / pl31-cloud."""
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    up = cu.VisonicCloudUplink(FakeHass(), _entry(esp_port, _options(cu, cloud_port)), "x")
    try:
        assert await up.async_start()
        await wait(1)
        assert len(_bridge_tasks()) == 2
        sup = up._task
        sup.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sup
        assert _bridge_tasks() == []
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_no_update_listener_and_only_this_loaded_entry_is_followed(cu):
    """An update listener makes HA log a report_usage warning on reconfigure (async_update_reload_and_abort)."""
    hass = FakeHass()
    entry = _entry(1, {})
    up = await cu.async_setup_cloud_uplink(hass, entry, "x")
    assert up is not None and not up.running
    assert entry.update_listeners == []
    calls = []

    async def counted():
        calls.append(1)

    up.async_options_updated = counted
    await _entry_changed(hass, _entry(1, {}, entry_id="other"))
    entry.state = ConfigEntryState.UNLOAD_IN_PROGRESS
    await _entry_changed(hass, entry)
    await _entry_changed(hass, entry, ConfigEntryChange.REMOVED)
    assert calls == []
    entry.state = ConfigEntryState.LOADED
    await _entry_changed(hass, entry)
    assert calls == [1]


def test_disabled_uplink_does_not_import_the_bridge():
    """cloud_uplink.py and the options form must not pull in direct/pl31 while the uplink is off."""
    import subprocess

    code = f"""
import sys, importlib
sys.path.insert(0, {str(pathlib.Path(__file__).parent)!r})
import conftest
import test_cloud_uplink as t
sys.modules.update(t._stub_modules())
cu = importlib.import_module(t.PKG + ".cloud_uplink")
assert cu.validate_cloud_uplink(cu.normalise_cloud_uplink_input({{"cloud_uplink": False}})) == {{}}
assert cu.validate_cloud_uplink({{"cloud_uplink": True, "cloud_uplink_panel_id": "1A2B3C"}}) == {{}}
loaded = [m for m in sys.modules if ".direct" in m]
assert loaded == [], loaded
print("ok")
"""
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "ok" in res.stdout, res.stderr[-2000:]


def test_uplink_strings_and_docs_stand_alone():
    """The uplink texts must match the defaults."""
    en = json.loads((INTEGRATION / "translations" / "en.json").read_text())
    step = json.dumps(en["options"]["step"]["parameters16"]).lower()
    assert "closes the session" in step  # why reading the panel settings stays allowed
    for doc in ("README.md", "info.md"):
        text = (REPO / doc).read_text()
        section = text[text.index("### Visonic Cloud Uplink"):]
        section = section[: section.index("\n### ", 1)]
        assert "change settings (default __off__)" in section
        assert "5 minutes" in section


# ------------------------------------------------------------------ the seam for another local master


@pytest.mark.asyncio
async def test_hold_busy_and_cache_expiry_are_safe_without_a_bridge(cu):
    up = cu.VisonicCloudUplink(FakeHass(), _entry(1, {}), "x")
    assert up.busy is None
    up.hold(True)
    up.hold(False)
    up.expire_download_cache("test")


@pytest.mark.asyncio
async def test_hold_reaches_the_bridge_and_survives_a_restart(cu):
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    entry = _entry(esp_port, _options(cu, cloud_port))
    up = cu.VisonicCloudUplink(FakeHass(), entry, "x")
    try:
        assert await up.async_start()
        bridge = up._uplink
        assert up.busy is None
        up.hold(True)
        assert bridge.held
        entry.options = _options(cu, cloud_port, **{cu.CONF_CLOUD_UPLINK_WINDOW: 5.0})
        await up.async_options_updated()
        assert up._uplink is not bridge and up._uplink.held  # a restart while held starts held
        up.hold(False)
        assert not up._uplink.held
        bridge = up._uplink
        bridge._queue.append(None)  # anything queued counts as busy
        assert up.busy == "cloud requests are queued"
        bridge._queue.clear()
        calls = []
        bridge.expire_download_cache = calls.append
        up.expire_download_cache("a local client wrote a setting")
        assert calls == ["a local client wrote a setting"]
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_bridge_waits_for_the_integrations_own_panel_link_and_its_command_lock(cu):
    esp_srv, cloud_srv, frames, wait, conn = await _servers()
    esp_port, cloud_port = esp_srv.sockets[0].getsockname()[1], cloud_srv.sockets[0].getsockname()[1]
    entry = _entry(esp_port, _options(cu, cloud_port))
    state = {"connected": False}
    lock = asyncio.Lock()
    entry.runtime_data = types.SimpleNamespace(
        coordinator=types.SimpleNamespace(_command_lock=lock, is_connected=lambda: state["connected"])
    )
    up = cu.VisonicCloudUplink(FakeHass(), entry, "x")
    try:
        assert await up.async_start()
        await asyncio.sleep(0.3)
        assert not up._esp.connected  # HA's link is down: no ESP slot taken
        state["connected"] = True
        await asyncio.wait_for(up._esp.connected_event.wait(), 5)
        await lock.acquire()
        assert up._uplink.local_busy() is True
        lock.release()
        assert up._uplink.local_busy() is False
    finally:
        await up.async_stop()
        esp_srv.close()
        cloud_srv.close()


@pytest.mark.asyncio
async def test_stop_listener_is_not_a_once_listener(cu):
    """A fired once-listener's remover logs 'Unable to remove unknown job listener' at unload."""
    hass = FakeHass()
    entry = _entry(1, {})
    up = await cu.async_setup_cloud_uplink(hass, entry, "x")
    assert hass.bus.once == [] and [e for e, _ in hass.bus.listeners] == ["homeassistant_stop"]
    up.async_hass_stopping(None)
    await asyncio.gather(*hass.tasks)
    up.async_hass_stopping(None)  # a second stop event does nothing
    assert len(hass.tasks) == 1
    for func in entry.on_unload:
        func()
    assert hass.bus.listeners == []
