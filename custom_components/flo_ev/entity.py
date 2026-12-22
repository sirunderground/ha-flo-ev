"""Base entity for FLO."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import FloAuthError, FloConnectionError, FloError
from .const import DOMAIN, MANUFACTURER
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .coordinator import FloCoordinator, FloStationData
from .helpers import custom_flat_rate, is_rate_reply


class FloEntity(CoordinatorEntity[FloCoordinator]):
    """Entity bound to one FLO station."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: FloCoordinator, uid: str, key: str) -> None:
        super().__init__(coordinator)
        self._uid = uid
        self._attr_unique_id = f"{uid}_{key}"
        self._attr_translation_key = key
        self._last_data: FloStationData = coordinator.data.stations[uid]
        st = self.data.station
        ref = st.get("physicalReference") or uid[:8]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, uid)},
            manufacturer=MANUFACTURER,
            model=st.get("model") or st.get("modelType"),
            name=(st.get("stationPreferences") or {}).get("nickname") or f"FLO {ref}",
            serial_number=ref,
            sw_version=st.get("firmwareVersion"),
        )

    @property
    def data(self) -> FloStationData:
        """Latest data for this station (last known data if it left the account)."""
        current = self.coordinator.data.stations.get(self._uid)
        if current is not None:
            self._last_data = current
        return self._last_data

    @property
    def available(self) -> bool:
        return super().available and self._uid in self.coordinator.data.stations

    # ------------------------------------------------------------- commands
    @property
    def uid(self) -> str:
        return self._uid

    async def _async_command(self, coro: Awaitable[Any]) -> None:
        """Run an API command, surface errors in the UI, then refresh state."""
        try:
            await coro
        except FloError as err:
            raise self._command_error(err) from err
        self.coordinator.async_refresh_soon()

    async def _async_change_schedule(
        self, build: Callable[[FloStationData], dict[str, Any] | None], error: str
    ) -> None:
        """Send the schedule returned by `build`, which gets the latest one known.

        FLO only takes whole schedules, so a change built on an outdated one would
        undo the change before it. `error` is raised when there is nothing to send.
        """
        coordinator = self.coordinator
        async with coordinator.schedule_locks[self.uid]:
            sched = build(coordinator.with_latest_schedule(self.uid, self.data))
            if sched is None:
                raise flo_error(error)
            await self._async_command(coordinator.api.async_set_schedule(self.uid, sched))
            coordinator.schedule_sent(self.uid, sched)

    def _command_error(self, err: FloError) -> HomeAssistantError:
        """Translated error for a failed command; a rejected login starts re-authentication."""
        if isinstance(err, FloAuthError) and self.coordinator.config_entry is not None:
            self.coordinator.config_entry.async_start_reauth(self.hass)
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"error": str(err)},
        )

    async def _async_read_energy_rate(self) -> dict[str, Any] | None:
        """FLO's current energy rate, or None if it can't be read."""
        try:
            reply = await self.coordinator.api.async_get_energy_rate(self.uid)
        except FloError:
            return None
        return reply if is_rate_reply(reply) else None

    async def _async_set_energy_rate(self, tariff_type: str, rate: float | None) -> None:
        """Save the energy rate at FLO, past sessions untouched, then show the result.

        The shown value comes from FLO's reply, or from a fresh read when the reply
        carries no rate, or from what was sent when neither is available. A
        connection error may hide a change FLO did apply, so the rate is read back
        before reporting a failure.
        """
        coordinator = self.coordinator
        uid = self.uid
        writes = coordinator.energy_rate_writes
        writes[uid] = writes.get(uid, 0) + 1
        try:
            reply = await coordinator.api.async_set_energy_rate(uid, tariff_type, rate, False)
        except FloConnectionError as err:
            current = await self._async_read_energy_rate()
            if current is None or not _matches(current, tariff_type, rate):
                raise self._command_error(err) from err
            reply = current
        except FloError as err:
            raise self._command_error(err) from err
        finally:
            writes[uid] = writes.get(uid, 0) + 1
        if not is_rate_reply(reply):
            reply = await self._async_read_energy_rate()
        if reply is None:
            previous = coordinator.energy_rate.get(uid)
            reply = {
                **(previous if isinstance(previous, dict) else {}),
                "activeTariffType": tariff_type,
                "customFlatRate": rate,
            }
        coordinator.energy_rate[uid] = reply
        coordinator.async_update_listeners()


def _matches(raw: dict[str, Any], tariff_type: str, rate: float | None) -> bool:
    """True if FLO's rate already is what was asked for."""
    if raw.get("activeTariffType") != tariff_type:
        return False
    return rate is None or custom_flat_rate(raw) == rate


def flo_error(key: str) -> HomeAssistantError:
    """Translated error raised by a control."""
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


def flo_validation_error(key: str) -> ServiceValidationError:
    """Translated error for a value the user can correct."""
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def async_setup_station_entities(
    coordinator: FloCoordinator,
    async_add_entities: AddEntitiesCallback,
    factory: Callable[[str], Iterable[Entity]],
) -> None:
    """Add entities for every station now, and for stations added to the account later."""
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        # The device of a charger that left the account was removed with its entities:
        # add them again if it comes back.
        known.difference_update([uid for uid in known if coordinator.station_is_gone(uid)])
        new = [uid for uid in coordinator.data.stations if uid not in known]
        if not new:
            return
        known.update(new)
        async_add_entities([e for uid in new for e in factory(uid)])

    _add_new()
    assert coordinator.config_entry is not None
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(_add_new))
