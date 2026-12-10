"""Data update coordinator for FLO."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FloApi, FloAuthError, FloError
from .const import (
    ACTIVE_SESSION_STATES,
    DOMAIN,
    EVENT_SESSION_ENDED,
    EVENT_SESSION_STARTED,
    FAST_UPDATE_INTERVAL,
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
    return station.get("chargingStationUid") or station.get("chargingStationId")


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
        # Last history import result per station uid (set by history import).
        self.history: dict[str, dict[str, Any]] = {}

    async def _async_update_data(self) -> FloData:
        try:
            stations = await self.api.async_get_home_stations()
            sessions = await self.api.async_get_sessions()
        except FloAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except FloError as err:
            raise UpdateFailed(f"Error talking to FLO: {err}") from err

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

        self._fire_session_events(data)
        return data

    def _fire_session_events(self, data: FloData) -> None:
        """Fire flo_ev_session_started / flo_ev_session_ended on state changes.

        Nothing is fired on the first poll after startup (no previous state).
        """
        for uid, st in data.stations.items():
            in_session = st.active or (st.station.get("evse") or {}).get("status") == "Charging"
            previous = self._in_session.get(uid)
            self._in_session[uid] = in_session
            if previous is None or previous == in_session:
                continue
            session = st.session or {}
            wh = session.get("energyTransferredWh")
            event = EVENT_SESSION_STARTED if in_session else EVENT_SESSION_ENDED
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
        def _refresh(_now=None) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        _refresh()
        for delay in (10, 30):
            async_call_later(self.hass, delay, _refresh)
