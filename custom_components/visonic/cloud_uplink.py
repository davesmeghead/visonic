"""PowerLink 3.1 cloud uplink for direct (ethernet) connections.

Keeps the Visonic cloud and app seeing the panel online, standing in for a PowerLink 3.1 module.
It joins the panel's TCP serial bridge (ESP32 stream_server) as an extra client, keeps a VIS-*
session to the Visonic receiver, relays cloud requests to the panel and backs off while Home
Assistant downloads the panel EPROM. The protocol code is in direct/pl31 (no Home Assistant
imports); this module starts and stops it for a config entry and reports its state. direct/pl31 is
imported only when the bridge starts (or an AES key is checked), so with the uplink off this module
loads nothing more than the options form needs.

Nothing here may break the alarm integration: every entry point catches and logs its own errors.
The AES key is never logged and never put in entity attributes.
"""

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import logging
import re
import time
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TYPE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify

from .const import (
    CONF_CLOUD_UPLINK,
    CONF_CLOUD_UPLINK_AES_KEY,
    CONF_CLOUD_UPLINK_ALLOW_ARM,
    CONF_CLOUD_UPLINK_ALLOW_DOWNLOAD,
    CONF_CLOUD_UPLINK_ALLOW_WRITE,
    CONF_CLOUD_UPLINK_BACKOFF,
    CONF_CLOUD_UPLINK_BACKOFF_MAX,
    CONF_CLOUD_UPLINK_ENCRYPTION,
    CONF_CLOUD_UPLINK_HOST,
    CONF_CLOUD_UPLINK_IMAGES,
    CONF_CLOUD_UPLINK_KEEPALIVE,
    CONF_CLOUD_UPLINK_MAX_WINDOW,
    CONF_CLOUD_UPLINK_PANEL_ID,
    CONF_CLOUD_UPLINK_PORT,
    CONF_CLOUD_UPLINK_START_ID,
    CONF_CLOUD_UPLINK_UPDATE_URL,
    CONF_CLOUD_UPLINK_WINDOW,
    DEFAULT_CLOUD_UPLINK_HOST,
    DEFAULT_CLOUD_UPLINK_PORT,
    DOMAIN,
    TRANSLATE_ERROR_UPLINK_AES_KEY,
    TRANSLATE_ERROR_UPLINK_PANEL_ID,
    TRANSLATE_ERROR_UPLINK_SETTING,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORE_SAVE_DELAY = 10.0
ATTRIBUTE_REFRESH = 30.0
RESTART_DELAY = 60.0  # after the bridge stopped unexpectedly
RESUME_DELAY = 2.0  # seconds the panel link must be up before the cloud connects
# The cloud re-runs its download cycle (09, 3E, 0F) about every 5 minutes, and each real one puts
# the panel into installer programming. Repeats are answered from the last real answers for this long.
DOWNLOAD_CACHE_TTL = 3600.0
# The cloud shows the panel online only while update.php is polled (SPEC 13); derived from the cloud host.
KEEPALIVE_URL = "https://{host}:8443/scripts/update.php"
# camera pictures the cloud asked for go up here, one POST per file (SPEC 13j)
FILM_URL = "https://{host}:8443/scripts/pir_film.php"

ETHERNET = "ethernet"  # visonic_types.DeviceType.ETHERNET (not imported: keeps this module light)
UPLINK_STATES = ["connected", "paused", "backing_off", "disconnected"]
SIGNAL_ADD_ENTITIES = "cloud_uplink"  # platform suffix for the dispatcher, as platform_manager uses

DEFAULTS: Mapping[str, Any] = {
    CONF_CLOUD_UPLINK: False,
    CONF_CLOUD_UPLINK_PANEL_ID: "",
    CONF_CLOUD_UPLINK_HOST: DEFAULT_CLOUD_UPLINK_HOST,
    CONF_CLOUD_UPLINK_PORT: DEFAULT_CLOUD_UPLINK_PORT,
    CONF_CLOUD_UPLINK_UPDATE_URL: "",
    CONF_CLOUD_UPLINK_ALLOW_DOWNLOAD: True,
    CONF_CLOUD_UPLINK_ALLOW_WRITE: False,
    CONF_CLOUD_UPLINK_ALLOW_ARM: False,
    CONF_CLOUD_UPLINK_IMAGES: True,
    CONF_CLOUD_UPLINK_KEEPALIVE: 0,
    CONF_CLOUD_UPLINK_START_ID: 6000,
    CONF_CLOUD_UPLINK_BACKOFF: 5,
    CONF_CLOUD_UPLINK_BACKOFF_MAX: 300,
    CONF_CLOUD_UPLINK_WINDOW: 10,
    CONF_CLOUD_UPLINK_MAX_WINDOW: 30,
    CONF_CLOUD_UPLINK_ENCRYPTION: False,
    CONF_CLOUD_UPLINK_AES_KEY: "",
}
# Optional text fields the frontend leaves out of the form result when they are cleared
TEXT_FIELDS = (CONF_CLOUD_UPLINK_PANEL_ID, CONF_CLOUD_UPLINK_UPDATE_URL, CONF_CLOUD_UPLINK_AES_KEY)

_PANEL_ID_RE = re.compile(r"[0-9A-Fa-f]{6}")


def cloud_uplink_settings(options: Mapping[str, Any]) -> dict[str, Any]:
    """The uplink settings from entry.options, with defaults for those not set yet."""
    return {key: options.get(key, default) for key, default in DEFAULTS.items()}


def normalise_cloud_uplink_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Tidy the options form result: cleared text fields, upper case panel id, compact key."""
    out = dict(user_input)
    for key in TEXT_FIELDS:
        out[key] = str(out.get(key) or "").strip()
    out[CONF_CLOUD_UPLINK_PANEL_ID] = out[CONF_CLOUD_UPLINK_PANEL_ID].upper()
    out[CONF_CLOUD_UPLINK_AES_KEY] = "".join(out[CONF_CLOUD_UPLINK_AES_KEY].split()).lower()
    if CONF_CLOUD_UPLINK_HOST in out:
        out[CONF_CLOUD_UPLINK_HOST] = str(out[CONF_CLOUD_UPLINK_HOST] or "").strip()
    return out


def _number(settings: Mapping[str, Any], key: str) -> float | None:
    try:
        return float(settings[key])
    except (KeyError, TypeError, ValueError):
        return None


def validate_cloud_uplink(options: Mapping[str, Any]) -> dict[str, str]:
    """Form errors (field -> translation key) for the uplink settings; empty when valid or disabled."""
    s = cloud_uplink_settings(options)
    if not s[CONF_CLOUD_UPLINK]:
        return {}
    errors: dict[str, str] = {}
    if not _PANEL_ID_RE.fullmatch(str(s[CONF_CLOUD_UPLINK_PANEL_ID] or "")):
        errors[CONF_CLOUD_UPLINK_PANEL_ID] = TRANSLATE_ERROR_UPLINK_PANEL_ID
    host = str(s[CONF_CLOUD_UPLINK_HOST] or "")
    if not host or any(c.isspace() for c in host):
        errors[CONF_CLOUD_UPLINK_HOST] = TRANSLATE_ERROR_UPLINK_SETTING
    port = _number(s, CONF_CLOUD_UPLINK_PORT)
    if port is None or port != int(port) or not 1 <= port <= 65535:
        errors[CONF_CLOUD_UPLINK_PORT] = TRANSLATE_ERROR_UPLINK_SETTING
    url = str(s[CONF_CLOUD_UPLINK_UPDATE_URL] or "")
    if url and not url.lower().startswith(("http://", "https://")):
        errors[CONF_CLOUD_UPLINK_UPDATE_URL] = TRANSLATE_ERROR_UPLINK_SETTING
    keepalive = _number(s, CONF_CLOUD_UPLINK_KEEPALIVE)
    if keepalive is None or keepalive < 0:
        errors[CONF_CLOUD_UPLINK_KEEPALIVE] = TRANSLATE_ERROR_UPLINK_SETTING
    start_id = _number(s, CONF_CLOUD_UPLINK_START_ID)
    if start_id is None or start_id != int(start_id) or not 1 <= start_id <= 9999:
        errors[CONF_CLOUD_UPLINK_START_ID] = TRANSLATE_ERROR_UPLINK_SETTING
    backoff = _number(s, CONF_CLOUD_UPLINK_BACKOFF)
    backoff_max = _number(s, CONF_CLOUD_UPLINK_BACKOFF_MAX)
    if backoff is None or backoff <= 0:
        errors[CONF_CLOUD_UPLINK_BACKOFF] = TRANSLATE_ERROR_UPLINK_SETTING
    elif backoff_max is None or backoff_max < backoff:
        errors[CONF_CLOUD_UPLINK_BACKOFF_MAX] = TRANSLATE_ERROR_UPLINK_SETTING
    window = _number(s, CONF_CLOUD_UPLINK_WINDOW)
    max_window = _number(s, CONF_CLOUD_UPLINK_MAX_WINDOW)
    if window is None or window < 0.5:
        errors[CONF_CLOUD_UPLINK_WINDOW] = TRANSLATE_ERROR_UPLINK_SETTING
    elif max_window is None or max_window < window:
        errors[CONF_CLOUD_UPLINK_MAX_WINDOW] = TRANSLATE_ERROR_UPLINK_SETTING
    if s[CONF_CLOUD_UPLINK_ENCRYPTION]:
        from .direct.pl31 import dc09  # noqa: PLC0415  only when encryption is on

        if dc09.key_error(s[CONF_CLOUD_UPLINK_AES_KEY]) is not None:
            errors[CONF_CLOUD_UPLINK_AES_KEY] = TRANSLATE_ERROR_UPLINK_AES_KEY
    return errors


def uplink_unique_ids(identifier: str) -> dict[str, str]:
    """Entity platform -> unique id of the two uplink diagnostic entities."""
    return {
        "binary_sensor": slugify(f"{identifier}_cloud_uplink_connected"),
        "sensor": slugify(f"{identifier}_cloud_uplink_state"),
    }


class VisonicCloudUplink:
    """Runs the PowerLink 3.1 bridge for one config entry. One object for the entry's lifetime."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, identifier: str) -> None:
        """Initialise; nothing runs until async_start."""
        self.hass = hass
        self.entry = entry
        self.identifier = identifier  # the alarm panel device the entities belong to
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.cloud_uplink.{entry.entry_id}", private=True
        )
        self._settings: dict[str, Any] | None = None  # what the running bridge was started with
        self._session: Any = None  # direct.pl31.session.CloudSession while running
        self._esp: Any = None  # direct.pl31.esp.EspStreamTransport
        self._uplink: Any = None  # direct.pl31.arbiter.Uplink
        self._keepalive: Any = None  # direct.pl31.keepalive.UpdateKeepAlive
        self._film: Any = None  # direct.pl31.film.FilmUploader (camera pictures to pir_film.php)
        self._keepalive_written = 0.0
        self._task: asyncio.Task | None = None
        self._last_id: int | None = None
        self._listeners: list[Callable[[], None]] = []
        self._entities_added = False
        self._stopping = False
        self._closed = False  # set by async_stop (unload, HA stop): nothing may start after it
        self._attrs_written = 0.0
        self._lock = asyncio.Lock()  # one start, stop or restart at a time
        self._held = False  # hold(): kept here so a restarted bridge starts held too

    # ------------------------------------------------------------------ state for the entities

    @property
    def running(self) -> bool:
        """True while the bridge is started."""
        return self._session is not None

    @property
    def connected(self) -> bool:
        """True while the cloud link is up."""
        return self._session is not None and self._session.connected

    @property
    def state(self) -> str:
        """connected, paused, backing_off or disconnected."""
        return self._session.state if self._session is not None else "disconnected"

    @property
    def unique_ids(self) -> dict[str, str]:
        """Entity platform -> unique id of the uplink diagnostic entities."""
        return uplink_unique_ids(self.identifier)

    @property
    def attributes(self) -> dict[str, Any]:
        """Diagnostic attributes: no host, key or panel data."""
        s = self._session
        if s is None:
            return {}
        last = s.last_request_time
        ka = self._keepalive.last_success if self._keepalive is not None else None
        return {
            "last_message_id": s.last_msg_id,
            "last_cloud_request": datetime.fromtimestamp(last, UTC).isoformat() if last else None,
            "cloud_connections": s.connections,
            "refused_requests": self._uplink.refused if self._uplink is not None else 0,
            "encrypted": s.encrypted,
            "last_keepalive": datetime.fromtimestamp(ka, UTC).isoformat() if ka else None,
        }

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Call update on each state change; returns the remover."""
        self._listeners.append(update)

        def remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return remove

    @callback
    def _async_state_changed(self) -> None:
        for update in list(self._listeners):
            try:
                update()
            except Exception:  # noqa: BLE001  an entity must not stop the bridge
                _LOGGER.exception("cloud uplink: entity update failed")

    # ------------------------------------------------------------------ sharing the panel line

    # Another local master on the same serial line (it reaches this object through
    # entry.runtime_data.cloud_uplink, duck-typed) asks busy, then hold(True) for one exchange,
    # then hold(False). Nothing here keeps a reference to that master.

    @property
    def busy(self) -> str | None:
        """Why the cloud has the panel line now (a request, an image, a download cycle), else None."""
        uplink = self._uplink
        if uplink is None:
            return None
        try:
            return uplink.busy
        except Exception:  # noqa: BLE001
            _LOGGER.exception("cloud uplink: busy check failed")
            return "the cloud uplink could not say whether it is busy"

    def hold(self, on: bool) -> None:
        """Keep cloud requests off the panel (and panel frames off the cloud) while held. Never raises."""
        self._held = bool(on)
        uplink = self._uplink
        if uplink is None:
            return
        try:
            uplink.hold(self._held)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("cloud uplink: hold failed")

    def expire_download_cache(self, why: str) -> None:
        """Panel settings may have changed: the next cloud download cycle goes to the panel. Never raises."""
        uplink = self._uplink
        if uplink is None:
            return
        try:
            uplink.expire_download_cache(why)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("cloud uplink: download cache expiry failed")

    def _coordinator_hooks(self) -> tuple[Callable[[], bool] | None, Callable[[], bool] | None]:
        """(local_busy, may_connect) from the integration's coordinator; None for what it lacks."""
        coordinator = getattr(getattr(self.entry, "runtime_data", None), "coordinator", None)
        local_busy: Callable[[], bool] | None = None
        may_connect: Callable[[], bool] | None = None
        lock = getattr(coordinator, "_command_lock", None)
        if callable(getattr(lock, "locked", None)):
            local_busy = lock.locked
        else:
            _LOGGER.debug("cloud uplink: no integration command lock found, cloud commands do not wait for it")
        if callable(getattr(coordinator, "is_connected", None)):

            def may_connect() -> bool:
                return bool(coordinator.is_connected())

        else:
            _LOGGER.debug("cloud uplink: no integration connection state found, the bridge connects at once")
        return local_busy, may_connect

    # ------------------------------------------------------------------ message id persistence

    @callback
    def _msg_id_used(self, msg_id: int) -> None:
        self._last_id = msg_id
        self._store.async_delay_save(self._store_data, STORE_SAVE_DELAY)
        # refresh the entity attributes (last id, last request), at most every ATTRIBUTE_REFRESH s
        now = time.monotonic()
        if now - self._attrs_written >= ATTRIBUTE_REFRESH:
            self._attrs_written = now
            self._async_state_changed()

    @callback
    def _keepalive_ok(self) -> None:
        # the first good keep-alive shows at once, later ones at most every ATTRIBUTE_REFRESH s
        now = time.monotonic()
        if not self._keepalive_written or now - self._keepalive_written >= ATTRIBUTE_REFRESH:
            self._keepalive_written = now
            self._async_state_changed()

    def _store_data(self) -> dict[str, Any]:
        return {"last_msg_id": self._last_id}

    async def _async_start_id(self, configured: int) -> int:
        """The message id to start from: one past the stored id, else the configured start."""
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001  a damaged store must not stop the uplink
            _LOGGER.warning("cloud uplink: message id store unreadable, starting at %d", configured)
            return configured
        last = stored.get("last_msg_id") if isinstance(stored, dict) else None
        if isinstance(last, int) and 1 <= last <= 9999:
            return 1 if last >= 9999 else last + 1  # codec.next_msg_id
        return configured

    # ------------------------------------------------------------------ start and stop

    async def async_start(self) -> bool:
        """Start the bridge when enabled and valid. Never raises. False once async_stop was called."""
        if self._closed:
            return False
        async with self._lock:
            if self._closed:
                return False
            return await self._async_start_guarded()

    async def _async_start_guarded(self) -> bool:
        try:
            return await self._async_start()
        except Exception:  # noqa: BLE001  the alarm integration must not be affected
            _LOGGER.exception("cloud uplink: failed to start, the alarm integration is unaffected")
            await self._async_stop()
            return False

    async def _async_start(self) -> bool:
        if self.running:
            return True
        settings = cloud_uplink_settings(self.entry.options)
        if not settings[CONF_CLOUD_UPLINK]:
            return False
        if self.entry.data.get(CONF_TYPE) != ETHERNET:
            _LOGGER.warning("cloud uplink: only available for ethernet connections, not started")
            return False
        if errors := validate_cloud_uplink(settings):
            _LOGGER.warning("cloud uplink: invalid settings (%s), not started", ", ".join(sorted(errors)))
            return False
        # The bridge code is loaded only now, when it is about to run.
        from .direct.pl31 import dc09  # noqa: PLC0415
        from .direct.pl31.arbiter import (  # noqa: PLC0415
            DEFAULT_NEVER_FORWARD,
            DEFAULT_UNSOLICITED,
            DOWNLOAD_TYPES,
            Uplink,
        )
        from .direct.pl31.esp import EspStreamTransport  # noqa: PLC0415
        from .direct.pl31.film import FilmUploader  # noqa: PLC0415
        from .direct.pl31.keepalive import UpdateKeepAlive  # noqa: PLC0415
        from .direct.pl31.session import CloudSession  # noqa: PLC0415
        key = None
        if settings[CONF_CLOUD_UPLINK_ENCRYPTION]:
            key = dc09.parse_key(settings[CONF_CLOUD_UPLINK_AES_KEY])
        start_id = await self._async_start_id(int(settings[CONF_CLOUD_UPLINK_START_ID]))
        if self._stopping:
            return False
        allow_download = bool(settings[CONF_CLOUD_UPLINK_ALLOW_DOWNLOAD])
        try:
            session = CloudSession(
                settings[CONF_CLOUD_UPLINK_HOST],
                int(settings[CONF_CLOUD_UPLINK_PORT]),
                settings[CONF_CLOUD_UPLINK_PANEL_ID],
                update_url=settings[CONF_CLOUD_UPLINK_UPDATE_URL] or None,
                keepalive_interval=float(settings[CONF_CLOUD_UPLINK_KEEPALIVE]) or None,
                backoff_initial=float(settings[CONF_CLOUD_UPLINK_BACKOFF]),
                backoff_max=float(settings[CONF_CLOUD_UPLINK_BACKOFF_MAX]),
                resume_delay=RESUME_DELAY,
                start_id=start_id,
                persist_ids=True,
                aes_key=key,
                on_state_change=self._async_state_changed,
                on_msg_id=self._msg_id_used,
            )
        except ImportError:
            _LOGGER.error("cloud uplink: encryption needs the 'cryptography' package, not started")
            return False
        film = None
        if settings[CONF_CLOUD_UPLINK_IMAGES]:
            film = FilmUploader(FILM_URL.format(host=settings[CONF_CLOUD_UPLINK_HOST]), session.panel_id)
        local_busy, may_connect = self._coordinator_hooks()
        # The ESP accepts only a few clients: the bridge connects only while HA's own link is up.
        esp = EspStreamTransport(self.entry.data[CONF_HOST], int(self.entry.data[CONF_PORT]), may_connect=may_connect)
        self._uplink = Uplink(
            session,
            esp,
            window=float(settings[CONF_CLOUD_UPLINK_WINDOW]),
            max_window=float(settings[CONF_CLOUD_UPLINK_MAX_WINDOW]),
            unsolicited_types=DEFAULT_UNSOLICITED,
            allow_arm=bool(settings[CONF_CLOUD_UPLINK_ALLOW_ARM]),
            allow_write=bool(settings[CONF_CLOUD_UPLINK_ALLOW_WRITE]),
            allow_download=allow_download,
            never_forward=DEFAULT_NEVER_FORWARD - DOWNLOAD_TYPES if allow_download else DEFAULT_NEVER_FORWARD,
            auto_stealth=not allow_download,
            foreign_download_stealth=allow_download,
            forward_images=bool(settings[CONF_CLOUD_UPLINK_IMAGES]),
            download_cache_ttl=DOWNLOAD_CACHE_TTL if allow_download else 0.0,
            local_busy=local_busy,
            film_uploader=film,
        )
        if self._held:
            self._uplink.hold(True)
        keepalive = UpdateKeepAlive(
            KEEPALIVE_URL.format(host=settings[CONF_CLOUD_UPLINK_HOST]), session.panel_id, on_success=self._keepalive_ok
        )
        self._session, self._esp, self._keepalive, self._settings = session, esp, keepalive, settings
        self._film = film
        self._last_id = None
        self._keepalive_written = 0.0
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(esp, session, keepalive), f"{DOMAIN} cloud uplink {self.entry.entry_id}"
        )
        _LOGGER.info(
            "cloud uplink: started for panel id ****%s, cloud %s:%s, message id %d%s%s%s%s",
            session.panel_id[-2:],
            session.host,
            session.port,
            start_id,
            ", downloads" if allow_download else "",
            ", writes" if settings[CONF_CLOUD_UPLINK_ALLOW_WRITE] else "",
            ", arm/disarm" if settings[CONF_CLOUD_UPLINK_ALLOW_ARM] else "",
            ", DC-09 AES (untested with the Visonic receiver)" if key else "",
        )
        self._async_add_entities()
        self._async_state_changed()
        return True

    async def _async_run(self, esp: Any, session: Any, keepalive: Any = None) -> None:
        """Supervise the two bridge tasks; restart both after RESTART_DELAY if one of them stops.

        The update.php keep-alive runs for the whole life of this task, through worker restarts and
        pauses. Cancelling this task (Home Assistant does that to background tasks on unload) cancels
        and awaits the worker tasks and the keep-alive too, so none is left running.
        """
        workers: set[asyncio.Task] = set()
        if keepalive is not None:
            keepalive.start()
        try:
            while not (self._stopping or self._closed):
                workers = {esp.start(), session.start()}
                done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
                if self._stopping or self._closed:
                    return
                for task in done:
                    if task.cancelled():
                        _LOGGER.error("cloud uplink: %s was cancelled", task.get_name())
                    elif task.exception() is not None:
                        _LOGGER.error("cloud uplink: %s failed: %s", task.get_name(), task.exception())
                    else:
                        _LOGGER.error("cloud uplink: %s stopped unexpectedly", task.get_name())
                await session.stop()
                await esp.stop()
                self._async_state_changed()
                _LOGGER.warning("cloud uplink: restarting in %.0f s", RESTART_DELAY)
                await asyncio.sleep(RESTART_DELAY)
        finally:
            for task in workers:
                task.cancel()
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
            if keepalive is not None:
                await keepalive.stop()

    async def async_stop(self) -> None:
        """Stop the bridge for good (unload, Home Assistant stop) and save the message id. Never raises."""
        self._closed = True  # before the lock: an update queued behind this stop must not restart
        async with self._lock:
            await self._async_stop()

    async def _async_stop(self) -> None:
        self._stopping = True
        try:
            session, esp, task, keepalive = self._session, self._esp, self._task, self._keepalive
            film, self._film = self._film, None
            self._session = self._esp = self._uplink = self._task = self._keepalive = None
            self._settings = None
            if session is not None:
                await session.stop()
            if esp is not None:
                await esp.stop()
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            if keepalive is not None:
                await keepalive.stop()
            if film is not None:
                await film.stop()
            if self._last_id is not None:
                await self._store.async_save(self._store_data())
            if session is not None:
                _LOGGER.info("cloud uplink: stopped")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("cloud uplink: error while stopping")
        finally:
            self._stopping = False
            self._async_state_changed()

    async def async_options_updated(self) -> None:
        """Restart, start or stop when the uplink options changed (other entry updates are ignored)."""
        if self._closed:
            return
        async with self._lock:
            if self._closed:
                return
            settings = cloud_uplink_settings(self.entry.options)
            if self._settings is not None and settings == self._settings:
                return
            if self._settings is None and not settings[CONF_CLOUD_UPLINK]:
                return
            await self._async_stop()
            if settings[CONF_CLOUD_UPLINK]:
                await self._async_start_guarded()
            else:
                self.async_remove_entities()

    @callback
    def async_hass_stopping(self, _event: Event) -> None:
        """Close the cloud and panel links when Home Assistant stops."""
        if self._closed:
            return
        self.hass.async_create_task(self.async_stop(), eager_start=True)

    # ------------------------------------------------------------------ entities

    @callback
    def _async_add_entities(self) -> None:
        if self._entities_added:
            return
        self._entities_added = True
        async_dispatcher_send(
            self.hass, f"{DOMAIN}_{self.entry.entry_id}_add_{SIGNAL_ADD_ENTITIES}", self
        )

    @callback
    def async_remove_entities(self) -> None:
        """Drop the diagnostic entities once the uplink is switched off."""
        registry = er.async_get(self.hass)
        for platform, unique_id in uplink_unique_ids(self.identifier).items():
            if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id):
                registry.async_remove(entity_id)
        self._entities_added = False


async def async_setup_cloud_uplink(
    hass: HomeAssistant, entry: ConfigEntry, identifier: str
) -> VisonicCloudUplink | None:
    """Create the entry's uplink (ethernet only) and start it if enabled. Never raises."""
    try:
        if entry.data.get(CONF_TYPE) != ETHERNET:
            return None
        uplink = VisonicCloudUplink(hass, entry, identifier)

        async def _options_updated() -> None:
            try:
                await uplink.async_options_updated()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("cloud uplink: options update failed")

        @callback
        def _entry_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
            # Not an update listener: with one, HA logs a report_usage warning whenever the
            # reconfigure flow calls async_update_reload_and_abort. The signal also fires on every
            # state change of every entry, so only this entry while loaded counts; unchanged uplink
            # settings are ignored by async_options_updated.
            if (
                change != ConfigEntryChange.UPDATED
                or changed.entry_id != entry.entry_id
                or changed.state is not ConfigEntryState.LOADED
            ):
                return
            hass.async_create_task(_options_updated(), eager_start=True)

        entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed))
        # async_listen, not async_listen_once: the remover of a once-listener that already fired
        # logs "Unable to remove unknown job listener" at unload. async_stop runs only once.
        entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, uplink.async_hass_stopping))
        if not await uplink.async_start() and not cloud_uplink_settings(entry.options)[CONF_CLOUD_UPLINK]:
            uplink.async_remove_entities()  # left over from when it was enabled
    except Exception:  # noqa: BLE001  the alarm integration must not be affected
        _LOGGER.exception("cloud uplink: setup failed, the alarm integration is unaffected")
        return None
    return uplink


async def async_remove_cloud_uplink_store(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the saved message id when the config entry is removed. Never raises."""
    try:
        await Store(hass, STORAGE_VERSION, f"{DOMAIN}.cloud_uplink.{entry.entry_id}").async_remove()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("cloud uplink: could not remove the message id store")
