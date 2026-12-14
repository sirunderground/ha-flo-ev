"""History import helpers and small pure functions."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import HomeAssistant

from custom_components.flo_ev import history
from custom_components.flo_ev.coordinator import _session_station_id
from custom_components.flo_ev.sensor import _ts

UTC = timezone.utc


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-02T03:04:05Z", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),
        ("2026-01-02T03:04:05", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)),  # no offset = UTC
        ("2026-01-02T03:04:05-05:00", datetime(2026, 1, 2, 8, 4, 5, tzinfo=UTC)),
        ("not a date", None),
        ("", None),
        (None, None),
        (12, None),
    ],
)
def test_parse(value, expected) -> None:
    assert history._parse(value) == expected


def test_hourly_buckets_split_and_skip() -> None:
    sessions = [
        # 90 minutes, 3 kWh: 2 kWh in the first hour slot (60 min), 1 kWh in the second (30 min)
        {"startDate": "2026-01-01T10:00:00Z", "endDate": "2026-01-01T11:30:00Z", "energyTransferredWh": 3000, "energyCost": 0.3, "currency": "CAD"},
        {"startDate": "2026-01-01T12:00:00Z", "endDate": "2026-01-01T11:00:00Z", "energyTransferredWh": 1000},  # ends before start
        {"startDate": "2026-01-01T12:00:00Z", "endDate": "2026-01-01T13:00:00Z", "energyTransferredWh": 0},  # no energy
        {"startDate": None, "endDate": "2026-01-01T13:00:00Z", "energyTransferredWh": 1000},  # missing start
        {"startDate": "2026-01-02T00:00:00Z", "endDate": "2026-01-02T01:00:00Z", "energyTransferredWh": 500, "energyCost": "n/a"},
    ]
    energy, cost, currency = history.hourly_buckets(sessions)
    h10 = datetime(2026, 1, 1, 10, tzinfo=UTC)
    h11 = datetime(2026, 1, 1, 11, tzinfo=UTC)
    assert energy[h10] == pytest.approx(2.0)
    assert energy[h11] == pytest.approx(1.0)
    assert energy[datetime(2026, 1, 2, 0, tzinfo=UTC)] == pytest.approx(0.5)
    assert cost[h10] == pytest.approx(0.2)
    assert datetime(2026, 1, 2, 0, tzinfo=UTC) not in cost  # non-numeric price ignored
    assert currency == "CAD"
    assert len(energy) == 3


def test_cumulative_rows_and_ids() -> None:
    rows = history.cumulative_rows({datetime(2026, 1, 1, 1, tzinfo=UTC): 2.0, datetime(2026, 1, 1, 0, tzinfo=UTC): 1.0})
    assert [r["sum"] for r in rows] == [1.0, 3.0]
    assert history.statistic_ids("H5-QV R52") == ("flo_ev:h5_qv_r52_energy", "flo_ev:h5_qv_r52_cost")


async def test_import_without_sessions(hass: HomeAssistant) -> None:
    api = MagicMock()
    api.async_get_session_history = AsyncMock(return_value=([], {}))
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        result = await history.async_import_history(hass, api, "uid", "REF", "FLO REF")
    add.assert_not_called()
    assert result["sessions"] == 0
    assert result["total_cost"] is None
    assert result["first_session"] is None
    assert result["cost_statistic"] is None


async def test_import_energy_without_currency(hass: HomeAssistant) -> None:
    api = MagicMock()
    sessions = [{"startDate": "2026-01-01T10:00:00Z", "endDate": "2026-01-01T11:00:00Z", "energyTransferredWh": 1000, "energyCost": 0.1}]
    api.async_get_session_history = AsyncMock(return_value=(sessions, {}))
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        result = await history.async_import_history(hass, api, "uid", "REF", "FLO REF")
    assert add.call_count == 1  # energy only: cost needs a currency
    assert add.call_args.args[1]["statistic_id"] == "flo_ev:ref_energy"
    assert result["cost_statistic"] is None
    assert result["total_kwh"] == 1.0


def test_session_station_id_variants() -> None:
    assert _session_station_id({"station": {"id": "a"}}) == "a"
    assert _session_station_id({"station": {"chargingStationUid": "b"}}) == "b"
    assert _session_station_id({"chargingStationUid": "c"}) == "c"
    assert _session_station_id({"stationId": "d"}) == "d"


def test_timestamp_parsing() -> None:
    assert _ts("2026-12-08T14:03:33.255+00:00").year == 2026
    assert _ts(None) is None


def test_buckets_at_charging_power() -> None:
    """Energy is placed at the charger's power from the start, not spread to unplug."""
    sessions = [
        # Plugged 10:00 -> 20:00, but 18.48 kWh at 9.24 kW is only 2 hours of charging.
        {"startDate": "2026-01-01T10:00:00Z", "endDate": "2026-01-01T20:00:00Z", "energyTransferredWh": 18480, "energyCost": 2.0, "currency": "CAD"},
    ]
    energy, cost, _ = history.hourly_buckets(sessions, power_kw=9.24)
    assert energy == {
        datetime(2026, 1, 1, 10, tzinfo=UTC): pytest.approx(9.24),
        datetime(2026, 1, 1, 11, tzinfo=UTC): pytest.approx(9.24),
    }
    assert sum(cost.values()) == pytest.approx(2.0)


def test_buckets_power_too_low_falls_back_to_even() -> None:
    """If the energy can't fit at that power before unplugging, spread it over the session."""
    sessions = [{"startDate": "2026-01-01T10:00:00Z", "endDate": "2026-01-01T11:00:00Z", "energyTransferredWh": 20000}]
    energy, _, _ = history.hourly_buckets(sessions, power_kw=9.24)
    assert energy == {datetime(2026, 1, 1, 10, tzinfo=UTC): pytest.approx(20.0)}


async def test_import_clears_old_rows_first(hass: HomeAssistant) -> None:
    api = MagicMock()
    sessions = [{"startDate": "2026-01-01T10:00:00Z", "endDate": "2026-01-01T20:00:00Z", "energyTransferredWh": 9240, "energyCost": 1.0, "currency": "CAD"}]
    api.async_get_session_history = AsyncMock(return_value=(sessions, {}))
    recorder = MagicMock()
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add,
    ):
        result = await history.async_import_history(hass, api, "uid", "REF", "FLO REF", power_kw=9.24)
    recorder.async_clear_statistics.assert_called_once_with(["flo_ev:ref_energy", "flo_ev:ref_cost"])
    assert add.call_count == 2
    assert result["hours"] == 1  # one hour of charging at 9.24 kW, not 10 spread-out hours


def test_live_session_as_finished() -> None:
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    live = history.live_session_as_finished(
        {"startDate": "2026-12-13T18:38:50+00:00", "energyTransferredWh": 4000, "cost": {"estimatedCost": 0.45, "currency": "CAD"}},
        now,
    )
    assert live == {
        "startDate": "2026-12-13T18:38:50+00:00",
        "endDate": "2026-12-13T20:00:00+00:00",
        "energyTransferredWh": 4000,
        "energyCost": 0.45,
        "currency": "CAD",
    }
    for bad in (
        {"energyTransferredWh": 4000},  # no start
        {"startDate": "2026-12-13T18:00:00Z", "energyTransferredWh": 0},  # nothing yet
        {"startDate": "2026-12-13T21:00:00Z", "energyTransferredWh": 10},  # starts after now
        {"startDate": "2026-12-13T18:00:00Z", "energyTransferredWh": "x"},
    ):
        assert history.live_session_as_finished(bad, now) is None


async def test_write_live_session(hass: HomeAssistant) -> None:
    finished = [
        {"startDate": "2026-12-10T10:00:00Z", "endDate": "2026-12-10T12:00:00Z", "energyTransferredWh": 10000, "energyCost": 1.0, "currency": "CAD"},
    ]
    live = {"startDate": "2026-12-13T18:30:00Z", "energyTransferredWh": 9240, "cost": {"estimatedCost": 1.0, "currency": "CAD"}}
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        hours = history.write_live_session(hass, "REF", "FLO REF", finished, live, now, power_kw=9.24)
    assert hours == 2  # 18:30-19:00 and 19:00-19:30 at 9.24 kW
    energy_rows = add.call_args_list[0].args[2]
    assert [r["start"] for r in energy_rows] == [
        datetime(2026, 12, 13, 18, tzinfo=UTC),
        datetime(2026, 12, 13, 19, tzinfo=UTC),
    ]
    # Cumulative sums continue from the finished sessions (10 kWh).
    assert energy_rows[0]["sum"] == pytest.approx(10 + 4.62)
    assert energy_rows[1]["sum"] == pytest.approx(10 + 9.24)
    cost_rows = add.call_args_list[1].args[2]
    assert cost_rows[-1]["sum"] == pytest.approx(2.0)


async def test_write_live_session_not_counted_twice(hass: HomeAssistant) -> None:
    """If FLO's history already lists the session, it isn't added a second time."""
    session = {"startDate": "2026-12-13T18:00:00Z", "endDate": "2026-12-13T19:00:00Z", "energyTransferredWh": 5000}
    live = {"startDate": "2026-12-13T18:00:00Z", "energyTransferredWh": 6000}
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        history.write_live_session(hass, "REF", "FLO REF", [session], live, now)
    assert add.call_args_list[0].args[2][-1]["sum"] == pytest.approx(6.0)
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        assert history.write_live_session(hass, "REF", "FLO REF", [], {"energyTransferredWh": 1}, now) == 0
    add.assert_not_called()
