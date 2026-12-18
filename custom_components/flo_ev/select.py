"""Energy cost calculation mode for FLO (custom rate, regional rate or off)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities, flo_error, flo_validation_error
from .helpers import TARIFF_CUSTOM, TARIFF_OFF, TARIFF_REGIONAL, custom_flat_rate

# Send one command to FLO at a time.
PARALLEL_UPDATES = 1

# Home Assistant option -> FLO tariffType
OPTIONS: dict[str, str] = {
    "custom": TARIFF_CUSTOM,
    "regional": TARIFF_REGIONAL,
    "off": TARIFF_OFF,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloCostCalculationSelect(coordinator, uid)]
    )


class FloCostCalculationSelect(FloEntity, SelectEntity):
    """How FLO estimates charging costs, as in the app's Energy cost setting."""

    _attr_options = list(OPTIONS)
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "cost_calculation")

    def _raw(self) -> Any:
        return self.coordinator.energy_rate.get(self._uid)

    @property
    def current_option(self) -> str | None:
        raw = self._raw()
        tariff = raw.get("activeTariffType") if isinstance(raw, dict) else None
        return next((option for option, value in OPTIONS.items() if value == tariff), None)

    async def async_select_option(self, option: str) -> None:
        # The custom rate is always sent along, as the app does, so FLO keeps it.
        # It is read fresh: the stored one can be hours old, or missing, and
        # sending a stale or empty rate would overwrite the one set in the app.
        current = await self._async_read_energy_rate()
        if current is None:
            raise flo_error("rate_unavailable")
        self.coordinator.energy_rate[self._uid] = current
        rate = custom_flat_rate(current)
        if option == "custom" and rate is None:
            raise flo_validation_error("no_custom_rate")
        await self._async_set_energy_rate(OPTIONS[option], rate)
