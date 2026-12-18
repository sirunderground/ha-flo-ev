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
        result = await history.async_import_history(hass, api, history.SessionStore(hass, "e1"), "uid", "REF", "FLO REF")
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
        result = await history.async_import_history(hass, api, history.SessionStore(hass, "e1"), "uid", "REF", "FLO REF")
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
        result = await history.async_import_history(hass, api, history.SessionStore(hass, "e1"), "uid", "REF", "FLO REF", power_kw=9.24)
    recorder.async_clear_statistics.assert_called_once_with(["flo_ev:ref_energy", "flo_ev:ref_cost"])
    assert add.call_count == 2
    assert result["hours"] == 1  # one hour of charging at 9.24 kW, not 10 spread-out hours


def _store(hass: HomeAssistant) -> history.SessionStore:
    return history.SessionStore(hass, "entry")


S1 = {"startDate": "2025-12-14T21:00:00Z", "endDate": "2025-12-14T23:00:00Z", "energyTransferredWh": 10000, "energyCost": 1.2, "currency": "CAD"}
S2 = {"startDate": "2026-12-01T01:00:00Z", "endDate": "2026-12-01T02:00:00Z", "energyTransferredWh": 5000, "energyCost": 0.6, "currency": "CAD"}


async def test_import_never_loses_older_sessions(hass: HomeAssistant) -> None:
    """A shorter reply from FLO (retention, page cap, glitch) keeps the older hours."""
    store = _store(hass)
    api = MagicMock()
    api.async_get_session_history = AsyncMock(return_value=([S1, S2], {}))
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics"):
        first = await history.async_import_history(hass, api, store, "uid", "REF", "FLO REF")
    api.async_get_session_history = AsyncMock(return_value=([S2], {}))  # S1 no longer listed
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        second = await history.async_import_history(hass, api, store, "uid", "REF", "FLO REF")
    assert first["total_kwh"] == second["total_kwh"] == 15.0
    assert second["sessions"] == 2
    assert add.call_args_list[0].args[2][-1]["sum"] == pytest.approx(15.0)


async def test_store_persists_and_reloads(hass: HomeAssistant, hass_storage) -> None:
    store = _store(hass)
    await store.async_load()
    store.merge_history("REF", [S1])
    await store._store.async_save(store._data)
    again = _store(hass)
    await again.async_load()
    assert [s["energyTransferredWh"] for s in again.sessions("REF")] == [10000]
    await again.async_remove()
    assert "flo_ev.entry.sessions" not in hass_storage


def test_store_merge_skips_bad_and_counts_new(hass: HomeAssistant) -> None:
    store = _store(hass)
    assert store.merge_history("REF", [S1, {"startDate": None}, {"startDate": "2026-01-01T00:00:00Z"}]) == 1
    assert store.merge_history("REF", [S1, S2]) == 1  # S1 known, S2 new
    assert len(store.sessions("REF")) == 2


def test_live_hours_recorded_and_used(hass: HomeAssistant) -> None:
    """Hours seen live replace the estimate: a scheduled charge lands where it happened."""
    store = _store(hass)
    start = "2026-12-15T23:00:00Z"  # plugged in at 23:00 (UTC), charging held until 03:00
    for hour, wh in ((23, 0), (1, 0), (3, 0), (4, 9000), (5, 18000)):
        day = 15 if hour == 23 else 16
        store.record_live("REF", {"startDate": start, "energyTransferredWh": wh}, datetime(2026, 12, day, hour, 0, tzinfo=UTC))
    energy, _, _ = history.hourly_buckets(store.sessions("REF"), power_kw=9.24, profiles=store.profiles("REF"))
    assert energy == {
        datetime(2026, 12, 16, 3, tzinfo=UTC): pytest.approx(9.0),
        datetime(2026, 12, 16, 4, tzinfo=UTC): pytest.approx(9.0),
    }
    # Without the recorded hours, the estimate would put it at 23:00-01:00.
    estimate, _, _ = history.hourly_buckets(store.sessions("REF"), power_kw=9.24)
    assert datetime(2026, 12, 15, 23, tzinfo=UTC) in estimate

    # FLO's history then lists the session (final 18.4 kWh, same start): hours are scaled.
    store.merge_history("REF", [{"startDate": start, "endDate": "2026-12-16T12:00:00Z", "energyTransferredWh": 18400, "energyCost": 2.0, "currency": "CAD"}])
    energy, cost, _ = history.hourly_buckets(store.sessions("REF"), power_kw=9.24, profiles=store.profiles("REF"))
    assert sum(energy.values()) == pytest.approx(18.4)
    assert energy[datetime(2026, 12, 16, 3, tzinfo=UTC)] == pytest.approx(9.2)
    assert sum(cost.values()) == pytest.approx(2.0)


def test_partial_live_hours_are_not_trusted(hass: HomeAssistant) -> None:
    """First seen mid-session (HA restarted): fall back to the estimate."""
    store = _store(hass)
    store.record_live("REF", {"startDate": "2026-12-16T10:00:00Z", "energyTransferredWh": 9000}, datetime(2026, 12, 16, 12, tzinfo=UTC))
    assert store.profiles("REF") == {}
    assert store.record_live("REF", {"startDate": None, "energyTransferredWh": 1}, datetime(2026, 12, 16, 12, tzinfo=UTC)) is None
    assert store.record_live("REF", {"startDate": "2026-12-16T13:00:00Z", "energyTransferredWh": 1}, datetime(2026, 12, 16, 12, tzinfo=UTC)) is None


def test_restarted_session_keeps_its_energy(hass: HomeAssistant) -> None:
    """FLO restarts a session mid-charge: the first one's energy stays counted."""
    store = _store(hass)
    a, b = "2026-12-16T14:54:00Z", "2026-12-16T14:55:35Z"
    store.record_live("REF", {"startDate": a, "energyTransferredWh": 0}, datetime(2026, 12, 16, 14, 54, 10, tzinfo=UTC))
    store.record_live("REF", {"startDate": a, "energyTransferredWh": 130}, datetime(2026, 12, 16, 14, 55, 7, tzinfo=UTC))
    store.record_live("REF", {"startDate": b, "energyTransferredWh": 0}, datetime(2026, 12, 16, 14, 55, 40, tzinfo=UTC))
    store.record_live("REF", {"startDate": b, "energyTransferredWh": 4600}, datetime(2026, 12, 16, 15, 25, tzinfo=UTC))
    energy, _, _ = history.hourly_buckets(store.sessions("REF"), profiles=store.profiles("REF"))
    assert sum(energy.values()) == pytest.approx(4.73)

    # FLO's history lists B with a slightly different start; the live record of B
    # is replaced and its hours move to FLO's record. A stays until FLO lists it.
    store.merge_history("REF", [{"startDate": "2026-12-16T14:55:00Z", "endDate": "2026-12-16T16:00:00Z", "energyTransferredWh": 4700}])
    energy, _, _ = history.hourly_buckets(store.sessions("REF"), profiles=store.profiles("REF"))
    assert sum(energy.values()) == pytest.approx(4.83)
    assert len(store.sessions("REF")) == 2


def test_live_meter_going_backwards_is_ignored(hass: HomeAssistant) -> None:
    store = _store(hass)
    start = "2026-12-16T10:00:00Z"
    for minute, wh in ((1, 0), (30, 4000), (31, 3900), (59, 8000)):
        store.record_live("REF", {"startDate": start, "energyTransferredWh": wh}, datetime(2026, 12, 16, 10, minute, tzinfo=UTC))
    assert sum(store.profiles("REF")[history.session_key(history._parse(start))].values()) == pytest.approx(8.1)


def test_spread_same_instant() -> None:
    hours: dict[str, float] = {}
    t = datetime(2026, 12, 16, 10, 30, tzinfo=UTC)
    history._spread(hours, t, t, 1.0)
    history._spread(hours, t, t, 0)
    assert hours == {"2026-12-16T10:00:00+00:00": 1.0}


async def test_write_live_session(hass: HomeAssistant) -> None:
    store = _store(hass)
    store.merge_history("REF", [S1])
    start = "2026-12-13T18:30:00Z"
    store.record_live("REF", {"startDate": start, "energyTransferredWh": 0}, datetime(2026, 12, 13, 18, 31, tzinfo=UTC))
    t0 = store.record_live("REF", {"startDate": start, "energyTransferredWh": 9240, "cost": {"estimatedCost": 1.0, "currency": "CAD"}}, datetime(2026, 12, 13, 19, 31, tzinfo=UTC))
    with patch("homeassistant.components.recorder.statistics.async_add_external_statistics") as add:
        hours = history.write_live_session(hass, store, "REF", "FLO REF", t0, power_kw=9.24)
    assert hours == 2
    energy_rows = add.call_args_list[0].args[2]
    assert [r["start"] for r in energy_rows] == [datetime(2026, 12, 13, 18, tzinfo=UTC), datetime(2026, 12, 13, 19, tzinfo=UTC)]
    assert energy_rows[-1]["sum"] == pytest.approx(10 + 9.24)  # continues from S1
    assert add.call_args_list[1].args[2][-1]["sum"] == pytest.approx(2.2)


def test_num_and_bad_profile_hours() -> None:
    assert history._num(True) is None
    assert history._num("2.5") == 2.5
    sessions = [{"startDate": "2026-12-16T10:00:00Z", "endDate": "2026-12-16T12:00:00Z", "energyTransferredWh": 2000}]
    key = history.session_key(history._parse("2026-12-16T10:00:00Z"))
    profiles = {key: {"not a date": 0.5, "2026-12-16T11:00:00+00:00": 1.5}}
    energy, _, _ = history.hourly_buckets(sessions, profiles=profiles)
    assert energy == {datetime(2026, 12, 16, 11, tzinfo=UTC): pytest.approx(1.5)}
