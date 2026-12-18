"""Shared fixtures."""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from custom_components.flo_ev.const import CONF_REFRESH_TOKEN, DOMAIN

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
UID = "station-uid-1"
USERNAME = "user@example.com"


def load_station() -> dict[str, Any]:
    return copy.deepcopy(json.loads((FIXTURES / "homestation.json").read_text())["ocpiHomeStations"][0])


# GET energyRate as seen on a FLO Home X3 in Quebec (Dec 2026).
ENERGY_RATE = {
    "chargingStationUid": UID,
    "activeTariffType": "CustomFlat",
    "customFlatRate": 0.11142,
    "customFlatRateCurrency": "CAD",
    "regionalTariff": {"regionalTariffUid": "r-1", "country": "CA", "province": "QC", "rate": 0.078, "currency": "CAD"},
}


def charging_session(**overrides: Any) -> dict[str, Any]:
    session = {
        "id": "session-1",
        "station": {"id": UID},
        "sessionState": "Charging",
        "amperage": 32,
        "amperageOffer": 40,
        "voltage": 240,
        "energyTransferredWh": 5500,
    }
    session.update(overrides)
    return session


def find_device(hass: HomeAssistant, uid: str):
    """Device of a charger (by its flo_ev identifier), or None."""
    from homeassistant.helpers import device_registry as dr

    return next(
        (d for d in dr.async_get(hass).devices if ("flo_ev", uid) in d.identifiers),
        None,
    )


@pytest.fixture(autouse=True)
def auto_enable(recorder_mock, enable_custom_integrations):
    """Recorder (manifest dependency) and custom integrations for every test."""
    yield


@pytest.fixture
def station() -> dict[str, Any]:
    return load_station()


@pytest.fixture
def mock_api(station: dict[str, Any]):
    """A fake FloApi used by both the integration and the config flow."""
    api = MagicMock()
    api.refresh_token = "refresh-1"
    api.async_login = AsyncMock()
    api.async_get_home_stations = AsyncMock(return_value=[station])
    api.async_get_sessions = AsyncMock(return_value=[])
    api.async_start_session = AsyncMock()
    api.async_stop_session = AsyncMock()
    api.async_opt_out_restrictions = AsyncMock()
    api.async_set_schedule = AsyncMock()
    api.async_set_configuration = AsyncMock()
    api.async_get_session_history = AsyncMock(return_value=([], {}))
    api.async_get_energy_rate = AsyncMock(return_value=ENERGY_RATE)
    api.async_set_energy_rate = AsyncMock(return_value=None)
    api.async_get_month_summary = AsyncMock(return_value={})
    with (
        patch("custom_components.flo_ev.FloApi", return_value=api) as api_cls,
        patch("custom_components.flo_ev.config_flow.FloApi", return_value=api),
    ):
        api.cls = api_cls
        yield api


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USERNAME,
        title=USERNAME,
        data={CONF_USERNAME: USERNAME, CONF_PASSWORD: "pw", CONF_REFRESH_TOKEN: "refresh-0"},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_integration(hass: HomeAssistant, config_entry: MockConfigEntry, mock_api):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()
