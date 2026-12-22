"""Diagnostics (Settings > Devices > FLO > Download diagnostics)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from . import FloConfigEntry
from .const import CONF_REFRESH_TOKEN

TO_REDACT = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_REFRESH_TOKEN,
    "associationCode",
    "ssid",
    "email",
    "userId",
    "cardNumber",
    # Charger identity: serial number, internal IDs and the nickname (may hold a name).
    "physicalReference",
    "chargingStationUid",
    "chargingStationId",
    "nickname",
}
# A session repeats the charger's internal ID in its station block.
SESSION_TO_REDACT = TO_REDACT | {"station", "stationId"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FloConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data.data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        # A list, not a dict keyed by station UID: keys are never redacted.
        "stations": [
            {
                "station": async_redact_data(s.station, TO_REDACT),
                "session": async_redact_data(s.session, SESSION_TO_REDACT),
                "active": s.active,
                "energy_rate": async_redact_data(
                    entry.runtime_data.energy_rate.get(uid), TO_REDACT
                ),
            }
            for uid, s in data.stations.items()
        ],
        "raw_sessions": async_redact_data(data.raw_sessions[:5], SESSION_TO_REDACT),
    }
