"""Data update coordinator for FLO."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
import copy
from dataclasses import dataclass, field, replace
from datetime import datetime
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FloApi, FloAuthError, FloError
from .history import SessionStore
from .const import (
    ACTIVE_SESSION_STATES,
    DOMAIN,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    FAST_UPDATE_INTERVAL,
    MISSING_POLLS_BEFORE_REMOVAL,
    OFFLINE_ISSUE_AFTER,
    SCHEDULE_SETTLE_TIME,
    STALE_DATA_TOLERANCE,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class FloStationData:
    """Station plus its current/last session."""

    station: dict[str, Any]
    session: dict[str, Any] | None = None
    active: bool = False


@dataclass
class FloData:
    """All data fetched in one poll."""

    stations: dict[str, FloStationData] = field(default_factory=dict)
    raw_sessions: list[dict[str, Any]] = field(default_factory=list)


def station_uid(station: dict[str, Any]) -> str:
    """Stable id of a station."""
    return str(station.get("chargingStationUid") or station.get("chargingStationId") or "")


def _session_station_id(session: dict[str, Any]) -> str | None:
    st = session.get("station")
    if isinstance(st, dict):
        return st.get("id") or st.get("chargingStationUid")
    return session.get("chargingStationUid") or session.get("stationId")


class FloCoordinator(DataUpdateCoordinator[FloData]):
    """Polls the FLO cloud."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: FloApi) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self._in_session: dict[str, bool] = {}
        # Last active session per station, to notice when FLO replaces it mid-charge.
        self._active_session: dict[str, dict[str, Any]] = {}
        # Every session seen (set up by async_setup_entry before the first refresh).
        self.store: SessionStore
        self._offline_since: dict[str, datetime] = {}
        self._last_success: datetime | None = None
        self._pending_refreshes: list[Callable[[], None]] = []
        # Last history import result per station uid (set by history import).
        self.history: dict[str, dict[str, Any]] = {}
        # FLO's electricity rate per station uid (refreshed with the history import).
        self.energy_rate: dict[str, Any] = {}
        # Rate changes saved per station uid; a rate read that started before the
        # latest change is dropped, so it can't put the old value back.
        self.energy_rate_writes: dict[str, int] = {}
        # Polls in a row without each known charger (0 = in the last reply).
        self.missing_polls: dict[str, int] = {}
        # One schedule change at a time per charger, each built on the last one sent.
        self.schedule_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._schedule_sent: dict[str, tuple[dict[str, Any], datetime]] = {}

    async def _async_update_data(self) -> FloData:
        started = dt_util.utcnow()
        try:
            stations = await self.api.async_get_home_stations()
            sessions = await self.api.async_get_sessions()
        except FloAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except FloError as err:
            if self._can_use_last_data():
                _LOGGER.debug("FLO unreachable (%s); keeping the last data for now", err)
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        self._last_success = dt_util.utcnow()
        data = FloData(raw_sessions=sessions)
        for station in stations:
            uid = station_uid(station)
            ids = {uid, station.get("chargingStationId")}
            mine = [s for s in sessions if _session_station_id(s) in ids]
            active = [s for s in mine if s.get("sessionState") in ACTIVE_SESSION_STATES]
            session = active[0] if active else (mine[0] if mine else None)
            data.stations[uid] = FloStationData(
                station=station, session=session, active=bool(active)
            )

        # Adaptive polling: faster while a vehicle is plugged in or charging.
        busy = any(
            s.active or (s.station.get("evse") or {}).get("status") not in (None, "Available")
            for s in data.stations.values()
        )
        new_interval = FAST_UPDATE_INTERVAL if busy else UPDATE_INTERVAL
        if new_interval != self.update_interval:
            _LOGGER.debug("Polling interval -> %s", new_interval)
            self.update_interval = new_interval

        self._count_missing_stations(data)
        self._settle_schedules(data, started)
        self._fire_session_events(data)
        self._update_offline_issues(data)
        return data

    def _count_missing_stations(self, data: FloData) -> None:
        if not data.stations:  # never drop everything because of an empty/odd reply
            return
        for uid in self.missing_polls:
            self.missing_polls[uid] += 1
        self.missing_polls.update(dict.fromkeys(data.stations, 0))

    def station_is_gone(self, uid: str) -> bool:
        """True once a charger has been missing from FLO's replies for several polls."""
        return self.missing_polls.get(uid, 0) >= MISSING_POLLS_BEFORE_REMOVAL

    def schedule_sent(self, uid: str, schedule: dict[str, Any]) -> None:
        """Remember a schedule FLO accepted; polls can show the old one for a while."""
        self._schedule_sent[uid] = (copy.deepcopy(schedule), dt_util.utcnow())

    def with_latest_schedule(self, uid: str, st: FloStationData) -> FloStationData:
        """`st` with the schedule to build the next change on."""
        if uid not in self._schedule_sent:
            return st
        return replace(st, station={**st.station, "schedule": self._schedule_sent[uid][0]})

    def _settle_schedules(self, data: FloData, started: datetime) -> None:
        """Forget a sent schedule once FLO reports it, or had time to.

        Decided at each successful poll, not when the next change is made: a change
        made in the FLO app after that must win, and data kept from before the change
        while FLO is unreachable must not.
        """
        for uid, st in data.stations.items():
            if uid not in self._schedule_sent:
                continue
            sent, when = self._schedule_sent[uid]
            if st.station.get("schedule") == sent or started - when >= SCHEDULE_SETTLE_TIME:
                del self._schedule_sent[uid]

    def _fire_session_events(self, data: FloData) -> None:
        """Fire flo_ev_session_started / flo_ev_session_ended on state changes.

        Nothing is fired on the first poll after startup (no previous state).
        """
        for uid, st in data.stations.items():
            in_session = st.active or (st.station.get("evse") or {}).get("status") == "Charging"
            previous = self._in_session.get(uid)
            self._in_session[uid] = in_session
            current = st.session if st.active and st.session else None
            last = self._active_session.get(uid)
            if current is not None:
                self._active_session[uid] = current
            else:
                self._active_session.pop(uid, None)
            if previous is None:
                continue
            if previous and in_session:
                # FLO sometimes ends a session and starts a new one while the car keeps
                # charging (seen after a settings change): report it as end + start.
                if (
                    last is not None
                    and current is not None
                    and last.get("id")
                    and current.get("id")
                    and last.get("id") != current.get("id")
                ):
                    self._fire(EVENT_SESSION_ENDED, uid, st, last)
                    self._fire(EVENT_SESSION_STARTED, uid, st, current)
                continue
            if previous == in_session:
                continue
            if in_session:
                self._fire(EVENT_SESSION_STARTED, uid, st, st.session or {})
            else:
                self._fire(EVENT_SESSION_ENDED, uid, st, st.session or last or {})

    def _fire(
        self, event: str, uid: str, st: FloStationData, session: dict[str, Any]
    ) -> None:
        wh = session.get("energyTransferredWh")
        event_data = {
            "station_uid": uid,
            "station_reference": st.station.get("physicalReference"),
            "session_id": session.get("id"),
            "session_state": session.get("sessionState"),
            "energy_kwh": round(wh / 1000, 3) if isinstance(wh, (int, float)) else None,
        }
        _LOGGER.debug("Firing %s: %s", event, event_data)
        self.hass.bus.async_fire(event, event_data)

    @callback
    def async_refresh_soon(self) -> None:
        """Refresh now and again a bit later (the charger needs a few seconds to react)."""

        @callback
        def _refresh(_now: datetime | None = None) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        # A new command supersedes the follow-up refreshes of the previous one.
        self._cancel_pending_refreshes()
        _refresh()
        for delay in (10, 30):
            self._pending_refreshes.append(async_call_later(self.hass, delay, _refresh))

    async def async_shutdown(self) -> None:
        """Cancel delayed refreshes when the config entry unloads."""
        self._cancel_pending_refreshes()
        await super().async_shutdown()

    def _cancel_pending_refreshes(self) -> None:
        while self._pending_refreshes:
            self._pending_refreshes.pop()()

    def _can_use_last_data(self) -> bool:
        """True while FLO has been unreachable for less than STALE_DATA_TOLERANCE."""
        return (
            self.data is not None
            and self._last_success is not None
            and dt_util.utcnow() - self._last_success < STALE_DATA_TOLERANCE
        )

    def _update_offline_issues(self, data: FloData) -> None:
        """Raise a repair issue when a charger has been offline for a while; clear it when back."""
        now = dt_util.utcnow()
        for uid, st in data.stations.items():
            issue_id = f"station_offline_{uid}"
            if st.station.get("connectionStatus") == "Online":
                self._offline_since.pop(uid, None)
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            since = self._offline_since.setdefault(uid, now)
            if now - since >= OFFLINE_ISSUE_AFTER:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="station_offline",
                    translation_placeholders={
                        "reference": st.station.get("physicalReference") or uid[:8],
                        "hours": str(int(OFFLINE_ISSUE_AFTER.total_seconds() // 3600)),
                    },
                )
