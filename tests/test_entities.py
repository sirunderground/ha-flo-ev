"""Sensor, binary sensor and control tests."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.flo_ev.api import FloCommandError

from .conftest import UID, charging_session, find_device

P = "flo_test123"


def state(hass: HomeAssistant, entity_id: str) -> str:
    st = hass.states.get(entity_id)
    assert st is not None, entity_id
    return st.state


async def test_idle_states(hass: HomeAssistant, setup_integration) -> None:
    assert state(hass, f"sensor.{P}_status") == "Available"
    assert state(hass, f"sensor.{P}_session_state") == "Idle"
    assert float(state(hass, f"sensor.{P}_power")) == 0
    assert float(state(hass, f"sensor.{P}_current")) == 0
    assert state(hass, f"sensor.{P}_voltage") == STATE_UNKNOWN
    assert state(hass, f"sensor.{P}_session_energy") == STATE_UNKNOWN
    assert float(state(hass, f"sensor.{P}_maximum_current")) == 40
    assert state(hass, f"binary_sensor.{P}_online") == STATE_ON
    assert state(hass, f"binary_sensor.{P}_vehicle_connected") == STATE_OFF
    assert state(hass, f"binary_sensor.{P}_charging") == STATE_OFF
    assert state(hass, f"switch.{P}_charging_session") == STATE_OFF
    assert state(hass, f"switch.{P}_charging_schedule") == STATE_OFF
    assert float(state(hass, f"number.{P}_current_limit")) == 40
    assert state(hass, f"lock.{P}_access") == "unlocked"
    assert state(hass, f"button.{P}_charge_now") == STATE_UNKNOWN
    assert state(hass, f"sensor.{P}_energy_last_31_days") == STATE_UNKNOWN


async def test_device_info(hass: HomeAssistant, setup_integration) -> None:
    device = find_device(hass, UID)
    assert device is not None
    assert device.name == "FLO TEST123"
    assert device.model == "FLO Home X3"
    assert device.sw_version == "3.2.4"
    assert device.serial_number == "TEST123"


async def test_disabled_by_default(hass: HomeAssistant, setup_integration) -> None:
    registry = er.async_get(hass)
    for entity_id in (f"sensor.{P}_current_offered", f"sensor.{P}_last_update"):
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None


async def test_charging_states(hass: HomeAssistant, mock_api, station, config_entry) -> None:
    station["evse"]["status"] = "Charging"
    mock_api.async_get_sessions.return_value = [
        {"id": "old", "station": {"id": UID}, "sessionState": "Completed", "energyTransferredWh": 1},
        charging_session(),
    ]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert state(hass, f"sensor.{P}_status") == "Charging"
    assert state(hass, f"sensor.{P}_session_state") == "Charging"
    assert float(state(hass, f"sensor.{P}_power")) == pytest.approx(7.68)
    assert float(state(hass, f"sensor.{P}_current")) == 32
    assert float(state(hass, f"sensor.{P}_voltage")) == 240
    assert float(state(hass, f"sensor.{P}_session_energy")) == 5.5
    assert state(hass, f"binary_sensor.{P}_vehicle_connected") == STATE_ON
    assert state(hass, f"binary_sensor.{P}_charging") == STATE_ON
    assert state(hass, f"switch.{P}_charging_session") == STATE_ON


@pytest.mark.parametrize(
    ("session", "power"),
    [
        (charging_session(power=6.5), 6.5),  # power reported directly
        (charging_session(voltage=None), None),  # can't compute
    ],
)
async def test_power_variants(hass: HomeAssistant, mock_api, config_entry, session, power) -> None:
    mock_api.async_get_sessions.return_value = [session]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    value = state(hass, f"sensor.{P}_power")
    assert (value == STATE_UNKNOWN) if power is None else float(value) == power


async def test_energy_variants(hass: HomeAssistant, mock_api, config_entry) -> None:
    mock_api.async_get_sessions.return_value = [
        charging_session(energyTransferredWh=None, energyTransferredKwh=3.25, amperage="bad")
    ]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert float(state(hass, f"sensor.{P}_session_energy")) == 3.25
    assert state(hass, f"sensor.{P}_current") == STATE_UNKNOWN


async def test_history_sensors(hass: HomeAssistant, setup_integration) -> None:
    coordinator = setup_integration.runtime_data
    coordinator.history[UID] = {
        "summary": {
            "last31Days": {"energyTransferredWh": 120500, "energyCost": 13.456, "currency": "CAD"},
            "last12Months": {"energyTransferredWh": 1929624, "energyCost": 208.07, "currency": "CAD"},
        }
    }
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert float(state(hass, f"sensor.{P}_energy_last_31_days")) == 120.5
    assert float(state(hass, f"sensor.{P}_energy_last_12_months")) == pytest.approx(1929.624)
    cost = hass.states.get(f"sensor.{P}_cost_last_12_months")
    assert float(cost.state) == 208.07
    assert cost.attributes["unit_of_measurement"] == "CAD"
    # Rolling windows go down as old sessions leave them: no state class, no statistics.
    assert "state_class" not in cost.attributes
    assert "state_class" not in hass.states.get(f"sensor.{P}_energy_last_31_days").attributes


async def _call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)


async def test_charging_switch(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _call(hass, "switch", "turn_on", f"switch.{P}_charging_session")
    mock_api.async_start_session.assert_awaited_once_with(UID, "1")
    await _call(hass, "switch", "turn_off", f"switch.{P}_charging_session")
    mock_api.async_stop_session.assert_awaited_once_with(UID)


async def test_command_refreshes_later(hass: HomeAssistant, mock_api, setup_integration) -> None:
    calls = mock_api.async_get_home_stations.await_count
    await _call(hass, "switch", "turn_off", f"switch.{P}_charging_session")
    await hass.async_block_till_done()
    for seconds in (11, 31):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done()
    assert mock_api.async_get_home_stations.await_count > calls


async def test_command_error_is_translated(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_stop_session.side_effect = FloCommandError("HTTP 409")
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "switch", "turn_off", f"switch.{P}_charging_session")
    assert err.value.translation_key == "command_failed"
    assert err.value.translation_placeholders == {"error": "HTTP 409"}


async def test_schedule_switch(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _call(hass, "switch", "turn_on", f"switch.{P}_charging_schedule")
    sent = mock_api.async_set_schedule.await_args.args
    assert sent[0] == UID and sent[1]["isEnabled"] is True
    await _call(hass, "switch", "turn_off", f"switch.{P}_charging_schedule")
    assert mock_api.async_set_schedule.await_args.args[1]["isEnabled"] is False


async def test_current_limit(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _call(hass, "number", "set_value", f"number.{P}_current_limit", value=24)
    sched = mock_api.async_set_schedule.await_args.args[1]
    outputs = [p["powerOutput"] for s in sched["seasons"] for c in s["chargingSchedules"] for p in c["timePeriods"]]
    assert outputs == [24, 0, 24]


async def test_lock(hass: HomeAssistant, mock_api, setup_integration) -> None:
    """Only the access setting is sent, so the charger doesn't re-apply every setting."""
    await _call(hass, "lock", "lock", f"lock.{P}_access")
    cfg = mock_api.async_set_configuration.await_args.args[1]
    assert cfg == {"restrictedAccess": {"version": "1.0.0", "value": True}}
    await _call(hass, "lock", "unlock", f"lock.{P}_access")
    assert mock_api.async_set_configuration.await_args.args[1] == {"restrictedAccess": {"version": "1.0.0", "value": False}}


@pytest.mark.parametrize("status", [400, 422])
async def test_lock_falls_back_to_full_configuration(hass: HomeAssistant, mock_api, setup_integration, status) -> None:
    mock_api.async_set_configuration.side_effect = [FloCommandError("bad", status), None]
    await _call(hass, "lock", "lock", f"lock.{P}_access")
    full = mock_api.async_set_configuration.await_args.args[1]
    assert full["restrictedAccess"]["value"] is True
    assert full["timezone"]["value"] == "America/Toronto"
    assert mock_api.async_set_configuration.await_count == 2


async def test_lock_other_error_is_not_retried(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_set_configuration.side_effect = FloCommandError("down", 503)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "lock", "lock", f"lock.{P}_access")
    assert mock_api.async_set_configuration.await_count == 1


async def test_charge_now(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await _call(hass, "button", "press", f"button.{P}_charge_now")
    mock_api.async_opt_out_restrictions.assert_awaited_once_with(UID, ["PowerRestrictionSchedule"])


async def test_missing_schedule_and_configuration(hass: HomeAssistant, mock_api, station, config_entry) -> None:
    del station["schedule"]
    del station["stationPreferences"]
    station["evse"]["connectors"] = []
    station["maxOutput"] = 32
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert state(hass, f"switch.{P}_charging_schedule") == STATE_UNKNOWN
    assert state(hass, f"number.{P}_current_limit") == STATE_UNKNOWN
    assert state(hass, f"lock.{P}_access") == STATE_UNKNOWN
    assert hass.states.get(f"number.{P}_current_limit").attributes["max"] == 32
    assert state(hass, f"sensor.{P}_maximum_current") == STATE_UNKNOWN

    for domain, service, entity_id, data, key in (
        ("switch", "turn_on", f"switch.{P}_charging_schedule", {}, "no_schedule"),
        ("number", "set_value", f"number.{P}_current_limit", {"value": 10}, "no_charging_period"),
        ("lock", "lock", f"lock.{P}_access", {}, "no_configuration"),
    ):
        with pytest.raises(HomeAssistantError) as err:
            await _call(hass, domain, service, entity_id, **data)
        assert err.value.translation_key == key


async def test_schedule_without_charging_period(hass: HomeAssistant, mock_api, station, config_entry) -> None:
    for season in station["schedule"]["seasons"]:
        for cs in season["chargingSchedules"]:
            for period in cs["timePeriods"]:
                period["powerOutput"] = 0
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, f"number.{P}_current_limit") == STATE_UNKNOWN
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "number", "set_value", f"number.{P}_current_limit", value=10)
    assert err.value.translation_key == "no_charging_period"


async def test_plugged_in_not_charging(hass: HomeAssistant, mock_api, station, config_entry) -> None:
    """X3 reports "PluggedIn" when a car is connected but not charging (seen live)."""
    station["evse"]["status"] = "PluggedIn"
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, f"binary_sensor.{P}_vehicle_connected") == STATE_ON
    assert state(hass, f"binary_sensor.{P}_charging") == STATE_OFF
    assert state(hass, f"switch.{P}_charging_session") == STATE_OFF
    assert state(hass, f"sensor.{P}_status") == "PluggedIn"
    assert setup_coordinator_interval(config_entry) == "fast"


@pytest.mark.parametrize(
    ("evse", "session_state", "charging", "session_switch"),
    [
        # Car full or paused: the charger still says "Charging", the session says otherwise.
        ("Charging", "NotCharging", STATE_OFF, STATE_ON),
        ("Charging", "SuspendedEV", STATE_OFF, STATE_ON),
        ("Charging", "Charging", STATE_ON, STATE_ON),
        ("Charging", "SuspendedEVSE", STATE_OFF, STATE_ON),
        # Session list not caught up yet: fall back to the charger's status.
        ("Charging", None, STATE_ON, STATE_ON),
        # Only a finished session listed: not active, so the charger's status decides.
        ("Charging", "Completed", STATE_ON, STATE_ON),
        # Charger status lagging behind an active charging session: the session wins.
        ("PluggedIn", "Charging", STATE_ON, STATE_ON),
        # Car plugged in, finished session only: nothing is charging.
        ("PluggedIn", "Completed", STATE_OFF, STATE_OFF),
    ],
)
async def test_charging_follows_session_state(
    hass: HomeAssistant, mock_api, station, config_entry, evse, session_state, charging, session_switch
) -> None:
    """binary_sensor.charging is on only while the car draws power (seen live on an X3)."""
    station["evse"]["status"] = evse
    mock_api.async_get_sessions.return_value = (
        [charging_session(sessionState=session_state, amperage=0)] if session_state else []
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, f"binary_sensor.{P}_charging") == charging
    assert state(hass, f"switch.{P}_charging_session") == session_switch
    assert state(hass, f"binary_sensor.{P}_vehicle_connected") == STATE_ON


def setup_coordinator_interval(entry) -> str:
    from custom_components.flo_ev.const import FAST_UPDATE_INTERVAL

    return "fast" if entry.runtime_data.update_interval == FAST_UPDATE_INTERVAL else "normal"


def test_charging_power_estimate(station) -> None:
    from custom_components.flo_ev.coordinator import FloStationData
    from custom_components.flo_ev.helpers import charging_power_kw

    assert charging_power_kw(FloStationData(station=station)) == pytest.approx(9.24)


async def test_energy_rate_sensor(hass: HomeAssistant, setup_integration) -> None:
    """The rate in use (custom flat here), with the regional one as an attribute."""
    rate = hass.states.get(f"sensor.{P}_energy_rate")
    assert float(rate.state) == pytest.approx(0.11142)
    assert rate.attributes["unit_of_measurement"] == "CAD/kWh"
    assert rate.attributes["tariff_type"] == "CustomFlat"
    assert rate.attributes["regional_rate"] == 0.078
    assert rate.attributes["state_class"] == "measurement"


REG = {"rate": 0.078, "currency": "CAD"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # --- the active tariff decides which rate is shown
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.11142, "customFlatRateCurrency": "CAD", "regionalTariff": REG}, (0.11142, "CAD"), id="custom-flat"),
        pytest.param({"activeTariffType": "Regional", "customFlatRate": 0.2, "regionalTariff": REG}, (0.078, "CAD"), id="regional-ignores-custom"),
        pytest.param({"regionalTariff": REG}, (0.078, "CAD"), id="type-missing-regional"),
        pytest.param({"activeTariffType": None, "regionalTariff": REG}, (0.078, "CAD"), id="type-none-regional"),
        pytest.param({"activeTariffType": 3, "regionalTariff": REG}, (0.078, "CAD"), id="type-not-a-string-regional"),
        pytest.param({"activeTariffType": "TimeOfUse", "regionalTariff": REG}, (0.078, "CAD"), id="unknown-non-custom-regional"),
        pytest.param({"activeTariffType": "customflat", "customFlatRate": 0.2, "regionalTariff": REG}, (0.078, "CAD"), id="type-case-sensitive"),
        pytest.param({"activeTariffType": "CustomTimeOfUse", "customFlatRate": 0.2, "regionalTariff": REG}, (None, None), id="unknown-custom-type"),
        pytest.param({"activeTariffType": "Custom", "customFlatRate": 0.2, "regionalTariff": REG}, (None, None), id="bare-custom-type"),
        # --- custom flat rate values
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": None, "regionalTariff": REG}, (None, None), id="custom-rate-none"),
        pytest.param({"activeTariffType": "CustomFlat", "regionalTariff": REG}, (None, None), id="custom-rate-missing"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": "0.1", "regionalTariff": REG}, (0.1, "CAD"), id="custom-rate-numeric-string"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 12, "customFlatRateCurrency": "CAD"}, (12.0, "CAD"), id="custom-rate-int"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0, "customFlatRateCurrency": "CAD"}, (0.0, "CAD"), id="custom-rate-zero"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": "abc", "customFlatRateCurrency": "CAD"}, (None, None), id="custom-rate-text"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": True, "customFlatRateCurrency": "CAD"}, (None, None), id="custom-rate-bool"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": [0.1], "customFlatRateCurrency": "CAD"}, (None, None), id="custom-rate-list"),
        # --- currency
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": "USD", "regionalTariff": REG}, (0.2, "USD"), id="custom-currency-wins"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "regionalTariff": REG}, (0.2, "CAD"), id="custom-currency-from-regional"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": "", "regionalTariff": REG}, (0.2, "CAD"), id="custom-currency-empty"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": " CAD "}, (0.2, "CAD"), id="currency-trimmed"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2}, (None, None), id="no-currency-anywhere"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": "  "}, (None, None), id="currency-blank"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": 124}, (None, None), id="currency-not-a-string"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": {"rate": 0.078}}, (None, None), id="regional-no-currency"),
        # --- regional tariff values and shapes
        pytest.param({"activeTariffType": "Regional", "regionalTariff": {"currency": "CAD"}}, (None, None), id="regional-rate-missing"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": {"rate": "x", "currency": "CAD"}}, (None, None), id="regional-rate-text"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": {"rate": "0.08", "currency": "CAD"}}, (0.08, "CAD"), id="regional-rate-string"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": None}, (None, None), id="regional-null"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": [REG]}, (None, None), id="regional-is-a-list"),
        pytest.param({"activeTariffType": "Regional", "regionalTariff": "CAD"}, (None, None), id="regional-is-a-string"),
        pytest.param({"activeTariffType": "CustomFlat", "customFlatRate": 0.2, "customFlatRateCurrency": "CAD", "regionalTariff": [1]}, (0.2, "CAD"), id="custom-with-odd-regional"),
        # --- the reply itself
        pytest.param({}, (None, None), id="empty-dict"),
        pytest.param(None, (None, None), id="none"),
        pytest.param("oops", (None, None), id="string"),
        pytest.param([REG], (None, None), id="list"),
        pytest.param(42, (None, None), id="number"),
    ],
)
def test_energy_rate_variants(raw, expected) -> None:
    from custom_components.flo_ev.helpers import energy_rate

    assert energy_rate(raw) == expected


@pytest.mark.parametrize(
    ("raw", "state_value", "unit", "attributes"),
    [
        pytest.param(
            {"activeTariffType": "Regional", "regionalTariff": [1]},
            STATE_UNKNOWN, None, {"tariff_type": "Regional", "custom_flat_rate": None, "regional_rate": None},
            id="odd-regional-does-not-crash",
        ),
        pytest.param(
            {"activeTariffType": "CustomTimeOfUse", "customFlatRate": "0.2", "regionalTariff": REG},
            STATE_UNKNOWN, None, {"tariff_type": "CustomTimeOfUse", "custom_flat_rate": 0.2, "regional_rate": 0.078},
            id="unknown-custom-keeps-attributes",
        ),
        pytest.param("not json", STATE_UNKNOWN, None, None, id="non-dict-no-attributes"),
        pytest.param(
            {"activeTariffType": "Regional", "regionalTariff": {"rate": 0.0812, "currency": "CAD"}},
            "0.0812", "CAD/kWh", {"tariff_type": "Regional", "custom_flat_rate": None, "regional_rate": 0.0812},
            id="regional",
        ),
    ],
)
async def test_energy_rate_entity_states(hass: HomeAssistant, mock_api, config_entry, raw, state_value, unit, attributes) -> None:
    mock_api.async_get_energy_rate.return_value = raw
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    rate = hass.states.get(f"sensor.{P}_energy_rate")
    assert rate.state == state_value
    assert rate.attributes.get("unit_of_measurement") == unit
    for key in ("tariff_type", "custom_flat_rate", "regional_rate"):
        assert rate.attributes.get(key) == (attributes or {}).get(key)
    if attributes is None:
        assert "tariff_type" not in rate.attributes


async def test_energy_rate_history_and_rate_both_fail(hass: HomeAssistant, mock_api, config_entry, caplog) -> None:
    from custom_components.flo_ev.api import FloConnectionError

    mock_api.async_get_session_history.side_effect = FloConnectionError("history down")
    mock_api.async_get_energy_rate.side_effect = FloConnectionError("rate down")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, f"sensor.{P}_energy_rate") == STATE_UNKNOWN
    assert "FLO history import failed" in caplog.text


async def test_energy_rate_several_chargers(hass: HomeAssistant, setup_integration) -> None:
    """One charger's rate failing doesn't stop the others; each keeps its own value."""
    from custom_components.flo_ev import _async_refresh_energy_rates
    from custom_components.flo_ev.api import FloCommandError

    coordinator = setup_integration.runtime_data
    stations = {"a": None, "b": None, "c": None}
    coordinator.energy_rate["b"] = {"activeTariffType": "Regional", "old": True}
    coordinator.missing_polls[UID] = 99  # left the account

    async def rate(uid: str):
        if uid == "b":
            raise FloCommandError("HTTP 500", 500)
        return {"activeTariffType": "CustomFlat", "uid": uid}

    coordinator.api.async_get_energy_rate.side_effect = rate
    await _async_refresh_energy_rates(coordinator, stations)
    assert coordinator.energy_rate == {
        "a": {"activeTariffType": "CustomFlat", "uid": "a"},
        "b": {"activeTariffType": "Regional", "old": True},  # last good value kept
        "c": {"activeTariffType": "CustomFlat", "uid": "c"},
    }


async def test_diagnostics_station_without_rate(hass: HomeAssistant, mock_api, config_entry) -> None:
    from custom_components.flo_ev.api import FloConnectionError
    from custom_components.flo_ev.diagnostics import async_get_config_entry_diagnostics

    mock_api.async_get_energy_rate.side_effect = FloConnectionError("down")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["stations"][0]["energy_rate"] is None


async def test_energy_rate_unknown_without_data(hass: HomeAssistant, mock_api, config_entry) -> None:
    from custom_components.flo_ev.api import FloConnectionError

    mock_api.async_get_energy_rate.side_effect = FloConnectionError("down")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    rate = hass.states.get(f"sensor.{P}_energy_rate")
    assert rate.state == STATE_UNKNOWN
    assert "tariff_type" not in rate.attributes
    assert "unit_of_measurement" not in rate.attributes
    # The history import still ran.
    assert UID in config_entry.runtime_data.history


async def test_energy_rate_fetched_when_history_fails(hass: HomeAssistant, mock_api, config_entry) -> None:
    from custom_components.flo_ev.api import FloConnectionError

    mock_api.async_get_session_history.side_effect = FloConnectionError("history down")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert UID not in config_entry.runtime_data.history
    assert float(state(hass, f"sensor.{P}_energy_rate")) == pytest.approx(0.11142)


async def test_energy_rate_refresh_keeps_last_good_value(hass: HomeAssistant, mock_api, setup_integration) -> None:
    from custom_components.flo_ev.api import FloConnectionError

    mock_api.async_get_energy_rate.side_effect = FloConnectionError("down")
    await hass.services.async_call("flo_ev", "import_history", {}, blocking=True)
    assert float(state(hass, f"sensor.{P}_energy_rate")) == pytest.approx(0.11142)

    mock_api.async_get_energy_rate.side_effect = None
    mock_api.async_get_energy_rate.return_value = {"activeTariffType": "Regional", "regionalTariff": {"rate": 0.0812, "currency": "CAD"}}
    await hass.services.async_call("flo_ev", "import_history", {}, blocking=True)
    rate = hass.states.get(f"sensor.{P}_energy_rate")
    assert float(rate.state) == pytest.approx(0.0812)
    assert rate.attributes["tariff_type"] == "Regional"


async def test_energy_rate_dropped_for_removed_station(hass: HomeAssistant, setup_integration) -> None:
    from custom_components.flo_ev import _async_refresh_energy_rates
    from custom_components.flo_ev.const import MISSING_POLLS_BEFORE_REMOVAL

    coordinator = setup_integration.runtime_data
    coordinator.energy_rate["gone"] = {"activeTariffType": "CustomFlat"}
    coordinator.missing_polls["gone"] = MISSING_POLLS_BEFORE_REMOVAL - 1
    await _async_refresh_energy_rates(coordinator, dict(coordinator.data.stations))
    assert set(coordinator.energy_rate) == {UID, "gone"}  # maybe only a brief absence
    coordinator.missing_polls["gone"] += 1
    await _async_refresh_energy_rates(coordinator, dict(coordinator.data.stations))
    assert set(coordinator.energy_rate) == {UID}


async def test_boolean_reading_is_not_a_number(hass: HomeAssistant, mock_api, config_entry) -> None:
    """A true/false where a number is expected shows unknown, not 1 or 0."""
    mock_api.async_get_sessions.return_value = [charging_session(amperage=True, voltage=False)]
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, f"sensor.{P}_current") == STATE_UNKNOWN
    assert state(hass, f"sensor.{P}_voltage") == STATE_UNKNOWN



async def test_command_with_rejected_login_starts_reauth(hass: HomeAssistant, mock_api, setup_integration) -> None:
    from custom_components.flo_ev.api import FloAuthError

    mock_api.async_stop_session.side_effect = FloAuthError("expired")
    with pytest.raises(HomeAssistantError):
        await _call(hass, "switch", "turn_off", f"switch.{P}_charging_session")
    await hass.async_block_till_done()
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == ["reauth"]
