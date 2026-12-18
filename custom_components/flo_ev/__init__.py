"""FLO EV Charger integration for Home Assistant."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import config_validation as cv
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import (
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import FloApi, FloError
from .const import (
    CONF_REFRESH_TOKEN,
    DOMAIN,
    EVENT_SESSION_ENDED,
    LIVE_WRITE_INTERVAL,
    SESSION_END_IMPORT_DELAYS,
)
from .coordinator import FloCoordinator, FloStationData
from .helpers import charging_power_kw, is_rate_reply
from .history import SessionStore, async_import_history, write_live_session

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

type FloConfigEntry = ConfigEntry[FloCoordinator]

_LOGGER = logging.getLogger(__name__)
HISTORY_INTERVAL = timedelta(hours=6)
SERVICE_IMPORT_HISTORY = "import_history"


def _ref_and_name(uid: str, st: FloStationData) -> tuple[str, str]:
    ref = st.station.get("physicalReference") or uid[:8]
    name = (st.station.get("stationPreferences") or {}).get("nickname") or f"FLO {ref}"
    return ref, name


async def _async_import_all(
    hass: HomeAssistant, coordinator: FloCoordinator
) -> dict[str, dict[str, Any]]:
    """Import history for every station of one entry; store results on the coordinator."""
    results: dict[str, dict[str, Any]] = {}
    stations = dict(coordinator.data.stations)
    try:
        for uid, st in stations.items():
            ref, name = _ref_and_name(uid, st)
            results[ref] = await async_import_history(
                hass,
                coordinator.api,
                coordinator.store,
                uid,
                ref,
                name,
                power_kw=charging_power_kw(st),
            )
            coordinator.history[uid] = results[ref]
    finally:
        # The rates are fetched even when a history import fails, after it, so a
        # slow rate call never delays the history.
        await _async_refresh_energy_rates(coordinator, stations)
        coordinator.async_update_listeners()
    return results


async def _async_refresh_energy_rates(
    coordinator: FloCoordinator, stations: dict[str, FloStationData]
) -> None:
    """Fetch FLO's electricity rate per station; keep the last good one on failure."""
    for uid in list(coordinator.energy_rate):
        if uid not in stations:
            del coordinator.energy_rate[uid]
    for uid in stations:
        writes = coordinator.energy_rate_writes.get(uid, 0)
        try:
            reply = await coordinator.api.async_get_energy_rate(uid)
        except FloError as err:
            _LOGGER.debug("FLO energy rate unavailable for %s: %s", uid[:8], err)
            continue
        if coordinator.energy_rate_writes.get(uid, 0) != writes:
            continue  # a change was saved meanwhile: this reply may be older
        if is_rate_reply(reply):
            coordinator.energy_rate[uid] = reply
        else:
            _LOGGER.debug("Unexpected FLO energy rate reply for %s: %r", uid[:8], reply)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the flo_ev.import_history action."""

    async def _handle(call: ServiceCall) -> ServiceResponse:
        out: dict[str, dict[str, Any]] = {}
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            try:
                out.update(await _async_import_all(hass, entry.runtime_data))
            except FloError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="history_import_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
        return {
            ref: {k: v for k, v in r.items() if k != "summary"}
            for ref, r in out.items()
        }

    # Admin only: the import rewrites the Energy statistics and calls the FLO cloud.
    async_register_admin_service(
        hass, DOMAIN, SERVICE_IMPORT_HISTORY, _handle, supports_response=SupportsResponse.OPTIONAL
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FloConfigEntry) -> bool:
    """Set up FLO from a config entry."""

    def _save_refresh_token(token: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REFRESH_TOKEN: token}
        )

    api = FloApi(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        on_refresh_token=_save_refresh_token,
        login_session=async_create_clientsession(hass),
    )
    coordinator = FloCoordinator(hass, entry, api)
    coordinator.store = SessionStore(hass, entry.entry_id)
    await coordinator.store.async_load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    @callback
    def _remove_stale_devices() -> None:
        """Drop devices for chargers that are no longer on the FLO account."""
        current = set(coordinator.data.stations)
        if not current:  # never wipe everything because of an empty/odd response
            return
        registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            uids = {i[1] for i in device.identifiers if i[0] == DOMAIN}
            if uids and not uids & current:
                registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)

    _remove_stale_devices()
    entry.async_on_unload(coordinator.async_add_listener(_remove_stale_devices))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _background_import(_now: datetime | None = None) -> None:
        try:
            await _async_import_all(hass, coordinator)
        except FloError as err:
            _LOGGER.warning("FLO history import failed: %s", err)

    entry.async_create_background_task(hass, _background_import(), "flo_ev history import")
    entry.async_on_unload(
        async_track_time_interval(hass, _background_import, HISTORY_INTERVAL)
    )

    # Live: while a session is in progress, record its energy hour by hour at every
    # poll, and rewrite its hours in the history statistics every few minutes.
    last_live_write: dict[str, datetime] = {}

    @callback
    def _write_live_sessions() -> None:
        now = dt_util.utcnow()
        for uid, st in coordinator.data.stations.items():
            if not st.active or not st.session:
                continue
            ref, name = _ref_and_name(uid, st)
            start = coordinator.store.record_live(ref, st.session, now)
            if start is None or uid not in coordinator.history:
                continue  # wait for the first import before writing statistics
            previous = last_live_write.get(uid)
            if (
                previous is not None
                and now - previous < LIVE_WRITE_INTERVAL
                and previous.hour == now.hour
            ):
                continue
            write_live_session(hass, coordinator.store, ref, name, start, charging_power_kw(st))
            last_live_write[uid] = now

    entry.async_on_unload(coordinator.async_add_listener(_write_live_sessions))

    # When a session ends, import the history soon instead of waiting up to 6 hours.
    # FLO can take a few minutes to list the finished session, so try twice.
    pending_imports: list[Callable[[], None]] = []

    @callback
    def _on_session_ended(event: Event[dict[str, Any]]) -> None:
        if event.data.get("station_uid") not in coordinator.data.stations:
            return

        @callback
        def _import(_now: datetime) -> None:
            entry.async_create_background_task(
                hass, _background_import(), "flo_ev history import after session"
            )

        for delay in SESSION_END_IMPORT_DELAYS:
            pending_imports.append(async_call_later(hass, delay, _import))

    entry.async_on_unload(hass.bus.async_listen(EVENT_SESSION_ENDED, _on_session_ended))

    @callback
    def _cancel_pending_imports() -> None:
        while pending_imports:
            pending_imports.pop()()

    entry.async_on_unload(_cancel_pending_imports)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FloConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: FloConfigEntry) -> None:
    """Delete the stored sessions when the integration is removed."""
    await SessionStore(hass, entry.entry_id).async_remove()
