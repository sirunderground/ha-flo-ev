"""Import FLO charging-session history into Home Assistant long-term statistics.

Each finished session (start, end, Wh, cost) is spread evenly over the hours it
covers, then written as two external statistics:

  flo_ev:<ref>_energy  (kWh, sum)  -> usable in Energy > Individual devices
  flo_ev:<ref>_cost    (currency, sum)

The whole history is recomputed on every import, so re-running it is safe
(rows for the same hour are overwritten, never added twice).

Every session ever seen is also kept in a small local store (SessionStore), so an
import never loses older hours when FLO's history answer is shorter than before
(retention limit, page cap, a partial reply). While a session is in progress, the
energy it delivers is recorded hour by hour; those real hours are used in place of
the estimate once the session is finished.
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
STORE_VERSION = 1
# Use the hours recorded live only when they cover most of the session's energy.
PROFILE_MIN_SHARE = 0.9
# A live-only session is dropped once a session in FLO's history covers its start.
MATCH_SLACK = timedelta(minutes=2)
# A session first seen this soon after its start is recorded in full: the charger is
# polled every minute, so the car often has some energy at the first poll already.
FIRST_SEEN_GRACE = timedelta(minutes=3)
# Longest time the store stays unwritten after a change (seconds). After a crash, the
# next poll adds the energy delivered since the last write; only a session not written
# at all yet falls back to the estimate.
SAVE_DELAY = 300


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


def session_key(start: datetime) -> str:
    """Key of a session in the store: its start in UTC, to the second."""
    return start.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def hourly_buckets(
    sessions: list[dict[str, Any]],
    power_kw: float | None = None,
    profiles: dict[str, dict[str, float]] | None = None,
) -> tuple[dict[datetime, float], dict[datetime, float], str | None]:
    """Return ({hour: kWh}, {hour: cost}, currency) for finished sessions.

    A session with hours recorded live (`profiles`, keyed by session_key) uses those
    hours, scaled to the session's final energy. Otherwise the energy is estimated:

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
        kwh = (_num(s.get("energyTransferredWh")) or 0) / 1000
        if start is None or end is None or end <= start or kwh <= 0:
            continue
        price = _num(s.get("energyCost"))
        currency = currency or s.get("currency")
        profile = (profiles or {}).get(session_key(start)) or {}
        recorded = sum(profile.values())
        if recorded > 0 and recorded >= PROFILE_MIN_SHARE * kwh:
            scale = kwh / recorded
            for hour_iso, value in profile.items():
                hour = _parse(hour_iso)
                if hour is None:
                    continue
                energy[hour] += value * scale
                if price is not None:
                    cost[hour] += price * value * scale / kwh
            continue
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
                if price is not None:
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


def _write_statistics(
    hass: HomeAssistant,
    ref: str,
    name: str,
    energy: dict[datetime, float],
    cost: dict[datetime, float],
    currency: str | None,
    from_hour: datetime | None = None,
) -> None:
    """Write cumulative hourly rows; with `from_hour`, only rows from that hour on."""
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from homeassistant.const import UnitOfEnergy

    energy_id, cost_id = statistic_ids(ref)

    def rows(buckets: dict[datetime, float]) -> list[StatisticData]:
        out = cumulative_rows(buckets)
        if from_hour is not None:
            out = [r for r in out if r["start"] >= from_hour]
        return cast("list[StatisticData]", out)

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
            rows(energy),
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
            rows(cost),
        )


class SessionStore:
    """Every FLO session seen, per charger, plus the hours recorded during live sessions.

    Stored in .storage/flo_ev.<entry_id>.sessions:
    {ref: {"sessions": {key: record}, "profiles": {key: {"hours": {hour: kWh},
    "last_wh": float, "last_seen": iso, "partial": bool}}}}
    A record marked "live" comes from a session in progress; it is replaced as soon
    as FLO's history lists that session.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        from homeassistant.helpers.storage import Store

        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"flo_ev.{entry_id}.sessions"
        )
        self._data: dict[str, Any] = {}
        self._save_pending = False
        self._closed = False

    async def async_load(self) -> None:
        self._data = await self._store.async_load() or {}

    async def async_remove(self) -> None:
        await self._store.async_remove()

    async def async_close(self) -> None:
        """Write what is pending, then never write again.

        Called when the config entry unloads: a late write from this store would
        overwrite the file of the one that replaces it, or recreate a deleted file.
        """
        self._closed = True
        if self._save_pending:
            self._save_pending = False
            await self._store.async_save(self._data)

    def _station(self, ref: str) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            self._data.setdefault(ref, {"sessions": {}, "profiles": {}}),
        )

    def _save(self) -> None:
        # Home Assistant postpones a delayed save each time it is asked for again, and
        # a charge changes the store every 20 s: ask only once until it's written.
        if self._closed or self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        return self._data

    def sessions(self, ref: str) -> list[dict[str, Any]]:
        return list(self._station(ref)["sessions"].values())

    def profiles(self, ref: str) -> dict[str, dict[str, float]]:
        return {
            key: p["hours"]
            for key, p in self._station(ref)["profiles"].items()
            if not p.get("partial")
        }

    def merge_history(self, ref: str, sessions: list[dict[str, Any]]) -> int:
        """Add FLO's finished sessions; return how many were new."""
        st = self._station(ref)
        known: dict[str, dict[str, Any]] = st["sessions"]
        ranges: list[tuple[datetime, datetime, str]] = []
        new = 0
        for s in sessions:
            start, end = _parse(s.get("startDate")), _parse(s.get("endDate"))
            if start is None or end is None:
                continue
            key = session_key(start)
            if key not in known or known[key].get("live"):
                new += key not in known
            known[key] = {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "energyTransferredWh": _num(s.get("energyTransferredWh")),
                "energyCost": _num(s.get("energyCost")),
                "currency": s.get("currency"),
            }
            ranges.append((start, end, key))
        # A live record whose start falls inside a session FLO now lists is that
        # session under another start time: drop it and keep its recorded hours.
        # Each listed session takes at most one live record, the closest by start,
        # so the session before a restart is not swallowed by the one after it.
        live = {
            key: start
            for key, rec in known.items()
            if rec.get("live") and (start := _parse(rec.get("startDate"))) is not None
        }
        for a, b, match in ranges:
            candidates = [k for k, t in live.items() if a - MATCH_SLACK <= t <= b]
            if not candidates:
                continue
            key = min(candidates, key=lambda k: abs((live[k] - a).total_seconds()))
            del live[key]
            del known[key]
            profiles = st["profiles"]
            if key in profiles and match not in profiles:
                profiles[match] = profiles.pop(key)
        self._save()
        return new

    def record_live(
        self, ref: str, session: dict[str, Any], now: datetime
    ) -> datetime | None:
        """Record the energy of an in-progress session; return its start."""
        start = _parse(session.get("startDate"))
        wh = _num(session.get("energyTransferredWh"))
        if start is None or wh is None or now <= start:
            return None
        st = self._station(ref)
        key = session_key(start)
        profile = st["profiles"].setdefault(
            key, {"hours": {}, "last_wh": None, "last_seen": None, "partial": False}
        )
        last_wh, last_seen = profile["last_wh"], _parse(profile["last_seen"])
        if last_wh is None:
            if wh > 0:
                # First seen mid-session: the earlier hours are unknown.
                profile["partial"] = now - start > FIRST_SEEN_GRACE
                _spread(profile["hours"], start, now, wh / 1000)
        elif wh > last_wh:
            _spread(profile["hours"], max(last_seen or start, start), now, (wh - last_wh) / 1000)
        profile["last_wh"], profile["last_seen"] = wh, now.isoformat()
        current = st["sessions"].get(key)
        if current is None or current.get("live"):
            cost = session.get("cost") or {}
            st["sessions"][key] = {
                "startDate": start.isoformat(),
                "endDate": now.isoformat(),
                "energyTransferredWh": wh,
                "energyCost": _num(cost.get("estimatedCost")),
                "currency": cost.get("currency"),
                "live": True,
            }
        self._save()
        return start


def _spread(hours: dict[str, float], start: datetime, end: datetime, kwh: float) -> None:
    """Add `kwh` to `hours` ({hour iso: kWh}), evenly over start..end."""
    if kwh <= 0:
        return
    if end <= start:
        key = start.replace(minute=0, second=0, microsecond=0).isoformat()
        hours[key] = hours.get(key, 0.0) + kwh
        return
    total = (end - start).total_seconds()
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        overlap = (min(end, hour + HOUR) - max(start, hour)).total_seconds()
        if overlap > 0:
            key = hour.isoformat()
            hours[key] = hours.get(key, 0.0) + kwh * overlap / total
        hour += HOUR


async def async_import_history(
    hass: HomeAssistant,
    api: FloApi,
    store: SessionStore,
    uid: str,
    ref: str,
    name: str,
    power_kw: float | None = None,
) -> dict[str, Any]:
    """Fetch the station's history, merge it into the store and rewrite the statistics.

    The statistics are cleared first, so hours that no longer have energy don't keep
    old rows. That is safe because they are rebuilt from every session ever seen,
    not only from what FLO returned this time.
    """
    # Imported here so the pure helpers above stay testable without Home Assistant.
    from homeassistant.components.recorder import get_instance

    fetched, summary = await api.async_get_session_history(uid)
    store.merge_history(ref, fetched)
    sessions = store.sessions(ref)
    energy, cost, currency = hourly_buckets(sessions, power_kw, store.profiles(ref))
    energy_id, cost_id = statistic_ids(ref)
    if energy:
        get_instance(hass).async_clear_statistics([energy_id, cost_id])
    _write_statistics(hass, ref, name, energy, cost, currency)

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
    _LOGGER.info(
        "FLO history imported for %s: %s",
        ref,
        {k: v for k, v in result.items() if k != "summary"},
    )
    return result


def write_live_session(
    hass: HomeAssistant,
    store: SessionStore,
    ref: str,
    name: str,
    start: datetime,
    power_kw: float | None = None,
) -> int:
    """Rewrite the statistics from the live session's first hour on; return hours written.

    Sums are rebuilt from every stored session, so a session that FLO restarted
    keeps its energy until FLO's history lists it.
    """
    energy, cost, currency = hourly_buckets(store.sessions(ref), power_kw, store.profiles(ref))
    from_hour = start.replace(minute=0, second=0, microsecond=0)
    _write_statistics(hass, ref, name, energy, cost, currency, from_hour)
    return sum(1 for hour in energy if hour >= from_hour)
