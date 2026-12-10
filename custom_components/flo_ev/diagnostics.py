"""Diagnostics (Settings > Devices > FLO > Download diagnostics)."""

from __future__ import annotations

from dataclasses import asdict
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
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FloConfigEntry
) -> dict[str, Any]:
    data = entry.runtime_data.data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "stations": async_redact_data(
            {uid: asdict(s) for uid, s in data.stations.items()}, TO_REDACT
        ),
        "raw_sessions": async_redact_data(data.raw_sessions[:5], TO_REDACT),
    }
