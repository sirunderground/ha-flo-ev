"""Helpers to read and rewrite FLO station data for commands."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

from .coordinator import FloStationData

MIN_AMPS = 6

# EVSE statuses meaning a vehicle is plugged in. "PluggedIn" is what an X3 reports
# when a car is connected but not charging.
PLUGGED_IN_STATUSES = frozenset(
    {"PluggedIn", "Charging", "Occupied", "Preparing", "SuspendedEV", "SuspendedEVSE", "Finishing"}
)


def evse_status(d: FloStationData) -> str | None:
    return (d.station.get("evse") or {}).get("status")


def evse_id(d: FloStationData) -> str:
    return str((d.station.get("evse") or {}).get("id") or "1")


def max_amps(d: FloStationData) -> int:
    connectors = (d.station.get("evse") or {}).get("connectors") or []
    try:
        return int(connectors[0]["maxAmperage"])
    except (IndexError, KeyError, TypeError, ValueError):
        return int(d.station.get("maxOutput") or 40)


# Measured on a FLO Home X3 at 40 A: the car draws 39 A at about 237 V (9.2 kW).
_EFFECTIVE_KW_PER_AMP = 0.975 * 237 / 1000


def charging_power_kw(d: FloStationData) -> float:
    """Typical real charging power for this charger (max amps at measured efficiency)."""
    return round(max_amps(d) * _EFFECTIVE_KW_PER_AMP, 2)


def is_charging(d: FloStationData) -> bool:
    return evse_status(d) == "Charging" or (
        d.active and (d.session or {}).get("sessionState") == "Charging"
    )


def is_drawing_power(d: FloStationData) -> bool:
    """True only while the car is actually taking energy.

    The charger keeps its status at "Charging" for the whole session, also while the
    car is full or paused, when the session itself reports "NotCharging". So the
    session state wins whenever a session is active.
    """
    if d.active and d.session:
        return d.session.get("sessionState") == "Charging"
    return evse_status(d) == "Charging"


def configurations(d: FloStationData) -> dict[str, Any]:
    return copy.deepcopy(
        (d.station.get("stationPreferences") or {}).get("configurations") or {}
    )


def restricted_access(d: FloStationData) -> bool | None:
    value = (configurations(d).get("restrictedAccess") or {}).get("value")
    return None if value is None else bool(value)


def schedule(d: FloStationData) -> dict[str, Any] | None:
    sched = d.station.get("schedule")
    return copy.deepcopy(sched) if isinstance(sched, dict) else None


def _periods(sched: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for season in sched.get("seasons") or []:
        for cs in season.get("chargingSchedules") or []:
            yield from cs.get("timePeriods") or []


def schedule_limit(d: FloStationData) -> int | None:
    """Highest powerOutput (A) among the schedule's charging periods."""
    sched = schedule(d)
    if not sched:
        return None
    values = [p.get("powerOutput") or 0 for p in _periods(sched)]
    values = [v for v in values if v > 0]
    return int(max(values)) if values else None


def schedule_with_limit(d: FloStationData, amps: int) -> dict[str, Any] | None:
    """Copy of the schedule where every charging period (powerOutput > 0) uses `amps`.

    Paused periods (powerOutput 0) are left alone, so the time windows don't change.
    """
    sched = schedule(d)
    if not sched:
        return None
    changed = False
    for period in _periods(sched):
        if (period.get("powerOutput") or 0) > 0:
            period["powerOutput"] = amps
            changed = True
    return sched if changed else None
