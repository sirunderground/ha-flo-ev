"""Base entity for FLO."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import FloError
from .const import DOMAIN, MANUFACTURER
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .coordinator import FloCoordinator, FloStationData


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
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.coordinator.async_refresh_soon()


def flo_error(key: str) -> HomeAssistantError:
    """Translated error raised by a control."""
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


def async_setup_station_entities(
    coordinator: FloCoordinator,
    async_add_entities: AddEntitiesCallback,
    factory: Callable[[str], Iterable[Entity]],
) -> None:
    """Add entities for every station now, and for stations added to the account later."""
    known: set[str] = set()

    @callback
    def _add_new() -> None:
        new = [uid for uid in coordinator.data.stations if uid not in known]
        if not new:
            return
        known.update(new)
        async_add_entities([e for uid in new for e in factory(uid)])

    _add_new()
    assert coordinator.config_entry is not None
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(_add_new))
