"""Setup, coordinator, events, repairs, history action and diagnostics tests."""

from __future__ import annotations

import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.flo_ev.api import FloAuthError, FloConnectionError
from custom_components.flo_ev.const import (
    CONF_REFRESH_TOKEN,
    DOMAIN,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    FAST_UPDATE_INTERVAL,
    MISSING_POLLS_BEFORE_REMOVAL,
    UPDATE_INTERVAL,
)
from custom_components.flo_ev.diagnostics import async_get_config_entry_diagnostics

from .conftest import UID, charging_session, find_device

P = "flo_test123"


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_setup_and_unload(hass: HomeAssistant, setup_integration) -> None:
    entry = setup_integration
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_setup_auth_failure_starts_reauth(hass: HomeAssistant, mock_api, config_entry) -> None:
    mock_api.async_get_home_stations.side_effect = FloAuthError("expired")
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == "reauth"


async def test_setup_connection_failure_retries(hass: HomeAssistant, mock_api, config_entry) -> None:
    mock_api.async_get_home_stations.side_effect = FloConnectionError("down")
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_refresh_token_is_saved(hass: HomeAssistant, mock_api, setup_integration) -> None:
    on_refresh = mock_api.cls.call_args.kwargs["on_refresh_token"]
    assert mock_api.cls.call_args.kwargs["refresh_token"] == "refresh-0"
    on_refresh("refresh-2")
    assert setup_integration.data[CONF_REFRESH_TOKEN] == "refresh-2"


async def test_entities_unavailable_when_flo_unreachable(hass: HomeAssistant, mock_api, setup_integration, freezer) -> None:
    # A short blip (DNS, network) keeps the last values.
    mock_api.async_get_home_stations.side_effect = FloConnectionError("down")
    await _refresh(hass, setup_integration)
    assert hass.states.get(f"sensor.{P}_status").state == "Available"
    # After 5 minutes without contact, entities become unavailable.
    freezer.tick(timedelta(minutes=6))
    await _refresh(hass, setup_integration)
    assert hass.states.get(f"sensor.{P}_status").state == STATE_UNAVAILABLE
    mock_api.async_get_home_stations.side_effect = None
    await _refresh(hass, setup_integration)
    assert hass.states.get(f"sensor.{P}_status").state == "Available"


async def test_auth_failure_after_setup(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_get_home_stations.side_effect = FloAuthError("expired")
    await _refresh(hass, setup_integration)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_stale_device_removed(hass: HomeAssistant, mock_api, config_entry) -> None:
    registry = dr.async_get(hass)
    old = registry.async_get_or_create(config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "old-uid")})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    # Missing from one reply only: kept until it's missing for several polls.
    assert registry.async_get(old.id) is not None
    for _ in range(MISSING_POLLS_BEFORE_REMOVAL - 1):
        await _refresh(hass, config_entry)
    assert registry.async_get(old.id) is None
    assert find_device(hass, UID) is not None


async def test_empty_station_list_keeps_devices(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_get_home_stations.return_value = []
    await _refresh(hass, setup_integration)
    assert find_device(hass, UID) is not None
    # Entities of the missing charger become unavailable instead of failing.
    assert hass.states.get(f"sensor.{P}_status").state == STATE_UNAVAILABLE


async def test_new_charger_is_added(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    second = copy.deepcopy(station)
    second["chargingStationUid"] = "station-uid-2"
    second["physicalReference"] = "TEST456"
    mock_api.async_get_home_stations.return_value = [station, second]
    await _refresh(hass, setup_integration)
    assert hass.states.get("sensor.flo_test456_status").state == "Available"


async def test_session_events_and_fast_polling(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    coordinator = setup_integration.runtime_data
    started = async_capture_events(hass, EVENT_SESSION_STARTED)
    ended = async_capture_events(hass, EVENT_SESSION_ENDED)
    assert coordinator.update_interval == UPDATE_INTERVAL

    station["evse"]["status"] = "Charging"
    mock_api.async_get_sessions.return_value = [charging_session()]
    await _refresh(hass, setup_integration)
    assert coordinator.update_interval == FAST_UPDATE_INTERVAL
    assert len(started) == 1
    assert started[0].data["station_reference"] == "TEST123"

    station["evse"]["status"] = "Available"
    mock_api.async_get_sessions.return_value = [charging_session(sessionState="Completed", energyTransferredWh=7250)]
    await _refresh(hass, setup_integration)
    assert coordinator.update_interval == UPDATE_INTERVAL
    assert len(ended) == 1
    assert ended[0].data["energy_kwh"] == 7.25


async def test_offline_repair_issue(hass: HomeAssistant, mock_api, station, setup_integration, freezer) -> None:
    issues = ir.async_get(hass)
    issue_id = f"station_offline_{UID}"
    station["connectionStatus"] = "Offline"
    await _refresh(hass, setup_integration)
    assert issues.async_get_issue(DOMAIN, issue_id) is None  # not yet: offline only briefly

    freezer.tick(timedelta(hours=3, minutes=1))
    await _refresh(hass, setup_integration)
    issue = issues.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"reference": "TEST123", "hours": "3"}

    station["connectionStatus"] = "Online"
    await _refresh(hass, setup_integration)
    assert issues.async_get_issue(DOMAIN, issue_id) is None


HISTORY = [
    {"startDate": "2025-12-14T21:10:23Z", "endDate": "2025-12-14T23:10:23Z", "energyTransferredWh": 10000, "energyCost": 1.2, "currency": "CAD"},
    {"startDate": "2026-01-02T01:00:00Z", "endDate": "2026-01-02T02:00:00Z", "energyTransferredWh": 5000, "energyCost": 0.6, "currency": "CAD"},
]


async def test_import_history_action(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_get_session_history.return_value = (HISTORY, {"last31Days": {"energyTransferredWh": 1000}})
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add_stats:
        response = await hass.services.async_call(DOMAIN, "import_history", {}, blocking=True, return_response=True)
    assert response["TEST123"]["sessions"] == 2
    assert response["TEST123"]["total_kwh"] == 15.0
    assert response["TEST123"]["total_cost"] == 1.8
    assert "summary" not in response["TEST123"]
    assert "raw_sessions" not in response["TEST123"]
    assert add_stats.call_count == 2
    assert setup_integration.runtime_data.history[UID]["summary"]["last31Days"]["energyTransferredWh"] == 1000


async def test_import_history_action_error(hass: HomeAssistant, mock_api, setup_integration) -> None:
    mock_api.async_get_session_history.side_effect = FloConnectionError("down")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "import_history", {}, blocking=True, return_response=True)
    assert err.value.translation_key == "history_import_failed"


async def test_import_history_action_is_admin_only(
    hass: HomeAssistant, mock_api, setup_integration, hass_read_only_user
) -> None:
    calls = mock_api.async_get_session_history.call_count  # setup's own import
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "import_history", {}, blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert mock_api.async_get_session_history.call_count == calls


async def test_background_import_runs_periodically(hass: HomeAssistant, mock_api, setup_integration, caplog) -> None:
    calls = mock_api.async_get_session_history.await_count
    assert calls >= 1  # imported at startup
    mock_api.async_get_session_history.side_effect = FloConnectionError("down")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=6, minutes=1))
    await hass.async_block_till_done()
    assert mock_api.async_get_session_history.await_count > calls
    assert "FLO history import failed" in caplog.text


async def test_diagnostics_redacted(hass: HomeAssistant, setup_integration) -> None:
    diag = await async_get_config_entry_diagnostics(hass, setup_integration)
    text = str(diag)
    assert "pw" not in [v for v in diag["entry"].values()]
    assert "SECRET-CODE" not in text
    assert "AP_FLO_TEST123" not in text
    assert "user@example.com" not in text
    assert "TEST123" not in text  # charger serial number
    assert UID not in text
    assert diag["stations"][0]["station"]["model"] == "FLO Home X3"
    assert diag["stations"][0]["energy_rate"]["customFlatRate"] == 0.11142


async def test_live_session_written_while_charging(hass: HomeAssistant, mock_api, station, setup_integration, freezer) -> None:
    coordinator = setup_integration.runtime_data
    coordinator.history[UID] = {"summary": {}}
    station["evse"]["status"] = "Charging"
    mock_api.async_get_sessions.return_value = [charging_session(startDate="2026-12-13T18:00:00Z")]
    with patch("custom_components.flo_ev.write_live_session") as write:
        await _refresh(hass, setup_integration)
        assert write.call_count == 1
        args = write.call_args.args
        assert args[1] is coordinator.store and args[2] == "TEST123"
        assert args[4].isoformat() == "2026-12-13T18:00:00+00:00" and args[5] == pytest.approx(9.24)

        await _refresh(hass, setup_integration)  # within 5 minutes: throttled
        assert write.call_count == 1

        freezer.tick(timedelta(minutes=6))
        await _refresh(hass, setup_integration)
        assert write.call_count == 2
    # Every poll recorded the session's energy, throttled or not.
    assert coordinator.store.sessions("TEST123")[0]["live"] is True


async def test_session_restart_fires_end_and_start(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    """FLO replacing the active session mid-charge is reported as end + start."""
    station["evse"]["status"] = "Charging"
    mock_api.async_get_sessions.return_value = [charging_session(id="a")]
    await _refresh(hass, setup_integration)
    events = async_capture_events(hass, "flo_ev_session_ended")
    started = async_capture_events(hass, "flo_ev_session_started")
    mock_api.async_get_sessions.return_value = [charging_session(id="b", energyTransferredWh=0)]
    with patch("custom_components.flo_ev.async_call_later") as later:
        await _refresh(hass, setup_integration)
    assert [e.data["session_id"] for e in events] == ["a"]
    assert [e.data["session_id"] for e in started] == ["b"]
    assert later.call_count == 2  # history import scheduled after the end
    await _refresh(hass, setup_integration)  # same session: nothing more
    assert len(events) == 1


async def test_remove_entry_deletes_store(hass: HomeAssistant, setup_integration, hass_storage) -> None:
    setup_integration.runtime_data.store._data = {"X": {"sessions": {}, "profiles": {}}}
    await setup_integration.runtime_data.store._store.async_save({"X": {}})
    assert f"flo_ev.{setup_integration.entry_id}.sessions" in hass_storage
    await hass.config_entries.async_remove(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert f"flo_ev.{setup_integration.entry_id}.sessions" not in hass_storage


async def test_no_live_write_without_history_or_session(hass: HomeAssistant, mock_api, station, setup_integration) -> None:
    coordinator = setup_integration.runtime_data
    coordinator.history.pop(UID, None)
    mock_api.async_get_sessions.return_value = [charging_session()]
    with patch("custom_components.flo_ev.write_live_session") as write:
        await _refresh(hass, setup_integration)  # history not imported yet
        coordinator.history[UID] = {"summary": {}}
        mock_api.async_get_sessions.return_value = []
        await _refresh(hass, setup_integration)  # no active session
    write.assert_not_called()


async def test_import_after_session_end(hass: HomeAssistant, mock_api, setup_integration) -> None:
    await hass.async_block_till_done()
    calls = mock_api.async_get_session_history.await_count
    hass.bus.async_fire(EVENT_SESSION_ENDED, {"station_uid": "someone-else"})
    hass.bus.async_fire(EVENT_SESSION_ENDED, {"station_uid": UID})
    await hass.async_block_till_done()
    for seconds in (61, 601):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await hass.async_block_till_done()
    assert mock_api.async_get_session_history.await_count == calls + 2


async def test_pending_imports_cancelled_on_unload(hass: HomeAssistant, mock_api, setup_integration) -> None:
    hass.bus.async_fire(EVENT_SESSION_ENDED, {"station_uid": UID})
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()
