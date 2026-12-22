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


def schedule_with_enabled(d: FloStationData, enabled: bool) -> dict[str, Any] | None:
    """Copy of the schedule turned on or off."""
    sched = schedule(d)
    if sched is not None:
        sched["isEnabled"] = enabled
    return sched


# --------------------------------------------------------------- energy rate
# activeTariffType values the FLO app knows (EnergyCostType in the app).
TARIFF_CUSTOM = "CustomFlat"
TARIFF_REGIONAL = "RegionalFlat"
TARIFF_OFF = "Off"


def num(value: Any) -> float | None:
    if isinstance(value, bool):  # True/False are not numbers here
        return None
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def regional_tariff(raw: dict[str, Any]) -> dict[str, Any]:
    regional = raw.get("regionalTariff")
    return regional if isinstance(regional, dict) else {}


def energy_rate(raw: Any) -> tuple[float | None, str | None]:
    """(rate per kWh, currency) FLO uses for cost estimates, from GET energyRate.

    activeTariffType says which rate is in use: "CustomFlat" for the rate entered in
    the FLO app, "Off" when cost calculation is turned off (no value), otherwise the
    regional utility rate. Another custom tariff type
    (not seen yet) gives no value rather than a rate FLO isn't using, and so does a
    rate without a currency (the unit would be missing).
    """
    if not isinstance(raw, dict):
        return None, None
    regional = regional_tariff(raw)
    tariff = raw.get("activeTariffType")
    if tariff == TARIFF_CUSTOM:
        rate = num(raw.get("customFlatRate"))
        currency = raw.get("customFlatRateCurrency") or regional.get("currency")
    elif tariff == TARIFF_OFF or (isinstance(tariff, str) and tariff.startswith("Custom")):
        return None, None
    else:
        rate, currency = num(regional.get("rate")), regional.get("currency")
    if rate is None or not isinstance(currency, str) or not currency.strip():
        return None, None
    return rate, currency.strip()


def custom_flat_rate(raw: Any) -> float | None:
    """The custom rate stored at FLO (kept even while another tariff is active)."""
    if not isinstance(raw, dict):
        return None
    rate = num(raw.get("customFlatRate"))
    return rate if rate is not None and rate > 0 else None


def rate_currency(raw: Any) -> str | None:
    """Currency of the rates, from the custom or the regional tariff."""
    if not isinstance(raw, dict):
        return None
    for value in (raw.get("customFlatRateCurrency"), regional_tariff(raw).get("currency")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def is_rate_reply(raw: Any) -> bool:
    """True for a reply that really carries an energy rate (GET/POST energyRate)."""
    return isinstance(raw, dict) and "activeTariffType" in raw
