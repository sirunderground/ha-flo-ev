"""FLO EV Charger integration for Home Assistant."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import config_validation as cv
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import (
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
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .api import FloApi, FloError
from .const import CONF_REFRESH_TOKEN, DOMAIN
from .coordinator import FloCoordinator
from .helpers import charging_power_kw
from .history import async_import_history

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

type FloConfigEntry = ConfigEntry[FloCoordinator]

_LOGGER = logging.getLogger(__name__)
HISTORY_INTERVAL = timedelta(hours=6)
SERVICE_IMPORT_HISTORY = "import_history"


async def _async_import_all(
    hass: HomeAssistant, coordinator: FloCoordinator
) -> dict[str, dict[str, Any]]:
    """Import history for every station of one entry; store results on the coordinator."""
    results: dict[str, dict[str, Any]] = {}
    for uid, st in coordinator.data.stations.items():
        ref = st.station.get("physicalReference") or uid[:8]
        name = (st.station.get("stationPreferences") or {}).get("nickname") or f"FLO {ref}"
        results[ref] = await async_import_history(
            hass, coordinator.api, uid, ref, name, power_kw=charging_power_kw(st)
        )
        coordinator.history[uid] = results[ref]
    coordinator.async_update_listeners()
    return results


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
        return {ref: {k: v for k, v in r.items() if k != "summary"} for ref, r in out.items()}

    hass.services.async_register(
        DOMAIN, SERVICE_IMPORT_HISTORY, _handle, supports_response=SupportsResponse.OPTIONAL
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
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FloConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
