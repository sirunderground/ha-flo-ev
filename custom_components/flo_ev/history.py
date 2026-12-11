"""Import FLO charging-session history into Home Assistant long-term statistics.

Each finished session (start, end, Wh, cost) is spread evenly over the hours it
covers, then written as two external statistics:

  flo_ev:<ref>_energy  (kWh, sum)  -> usable in Energy > Individual devices
  flo_ev:<ref>_cost    (currency, sum)

The whole history is recomputed on every import, so re-running it is safe
(rows for the same hour are overwritten, never added twice).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import logging
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticData
    from homeassistant.core import HomeAssistant

    from .api import FloApi

_LOGGER = logging.getLogger(__name__)

HOUR = timedelta(hours=1)


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:  # FLO dates without offset are treated as UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hourly_buckets(
    sessions: list[dict[str, Any]],
    power_kw: float | None = None,
) -> tuple[dict[datetime, float], dict[datetime, float], str | None]:
    """Return ({hour: kWh}, {hour: cost}, currency) for finished sessions.

    FLO only gives a session's start, end (unplug) and energy. With `power_kw`
    (the charger's real charging power), the energy is placed from the start of
    the session at that power until it's delivered, which matches how a car
    charges. Without it, or when the energy can't fit at that power before the
    end, it's spread evenly over the whole session.
    """
    energy: dict[datetime, float] = defaultdict(float)
    cost: dict[datetime, float] = defaultdict(float)
    currency = None
    for s in sessions:
        start, end = _parse(s.get("startDate")), _parse(s.get("endDate"))
        kwh = (s.get("energyTransferredWh") or 0) / 1000
        if start is None or end is None or end <= start or kwh <= 0:
            continue
        price = s.get("energyCost")
        currency = currency or s.get("currency")
        if power_kw and power_kw > 0:
            charge_end = start + timedelta(hours=kwh / power_kw)
            if charge_end < end:
                end = charge_end
        total = (end - start).total_seconds()
        hour = start.replace(minute=0, second=0, microsecond=0)
        while hour < end:
            overlap = (min(end, hour + HOUR) - max(start, hour)).total_seconds()
            if overlap > 0:
                share = overlap / total
                energy[hour] += kwh * share
                if isinstance(price, (int, float)):
                    cost[hour] += price * share
            hour += HOUR
    return dict(energy), dict(cost), currency


def cumulative_rows(buckets: dict[datetime, float]) -> list[dict[str, Any]]:
    rows, running = [], 0.0
    for hour in sorted(buckets):
        running += buckets[hour]
        rows.append({"start": hour, "state": round(running, 4), "sum": round(running, 4)})
    return rows


def statistic_ids(ref: str) -> tuple[str, str]:
    slug = "".join(c if c.isalnum() else "_" for c in ref.lower())
    return f"flo_ev:{slug}_energy", f"flo_ev:{slug}_cost"


async def async_import_history(
    hass: HomeAssistant,
    api: FloApi,
    uid: str,
    ref: str,
    name: str,
    power_kw: float | None = None,
) -> dict[str, Any]:
    """Fetch the station's history and write it as external statistics.

    The two statistics are cleared first, so hours that no longer have energy
    (for example after a change in how sessions are spread) don't keep old rows.
    """
    # Imported here so the pure helpers above stay testable without Home Assistant.
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from homeassistant.const import UnitOfEnergy

    sessions, summary = await api.async_get_session_history(uid)
    energy, cost, currency = hourly_buckets(sessions, power_kw)
    energy_id, cost_id = statistic_ids(ref)
    if energy:
        get_instance(hass).async_clear_statistics([energy_id, cost_id])

    if energy:
        async_add_external_statistics(
            hass,
            {
                "source": "flo_ev",
                "statistic_id": energy_id,
                "name": f"{name} energy (history)",
                "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
                "unit_class": "energy",
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
            },
            cast("list[StatisticData]", cumulative_rows(energy)),
        )
    if cost and currency:
        async_add_external_statistics(
            hass,
            {
                "source": "flo_ev",
                "statistic_id": cost_id,
                "name": f"{name} cost (history)",
                "unit_of_measurement": currency,
                "unit_class": None,
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
            },
            cast("list[StatisticData]", cumulative_rows(cost)),
        )

    starts = [d for d in (_parse(s.get("startDate")) for s in sessions) if d]
    result = {
        "sessions": len(sessions),
        "hours": len(energy),
        "total_kwh": round(sum(energy.values()), 2),
        "total_cost": round(sum(cost.values()), 2) if cost else None,
        "currency": currency,
        "first_session": min(starts).isoformat() if starts else None,
        "last_session": max(starts).isoformat() if starts else None,
        "energy_statistic": energy_id,
        "cost_statistic": cost_id if cost and currency else None,
        "summary": summary,
    }
    _LOGGER.info("FLO history imported for %s: %s", ref, {k: v for k, v in result.items() if k != "summary"})
    return result
