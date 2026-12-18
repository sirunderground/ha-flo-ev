"""Current limit for FLO (applied through the charging schedule)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities, flo_error, flo_validation_error
from .helpers import (
    MIN_AMPS,
    TARIFF_CUSTOM,
    custom_flat_rate,
    max_amps,
    rate_currency,
    schedule_limit,
    schedule_with_limit,
)

# Custom energy rate bounds, in currency per kWh. The FLO app has no hard limit
# (it only warns outside the usual range); these keep obvious typos out.
MIN_RATE = 0.00001
MAX_RATE = 10.0
RATE_DECIMALS = 5

# Send one command to FLO at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator,
        async_add_entities,
        lambda uid: [FloCurrentLimit(coordinator, uid), FloCustomEnergyRate(coordinator, uid)],
    )


class FloCurrentLimit(FloEntity, NumberEntity):
    """Amps used by every charging period of the schedule.

    FLO applies the schedule only while it is enabled (see the Charging schedule switch).
    """

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_native_min_value = MIN_AMPS
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "current_limit")

    @property
    def native_max_value(self) -> float:
        return max_amps(self.data)

    @property
    def native_value(self) -> float | None:
        return schedule_limit(self.data)

    async def async_set_native_value(self, value: float) -> None:
        amps = max(MIN_AMPS, min(int(round(value)), max_amps(self.data)))
        sched = schedule_with_limit(self.data, amps)
        if sched is None:
            raise flo_error("no_charging_period")
        await self._async_command(self.coordinator.api.async_set_schedule(self.uid, sched))


class FloCustomEnergyRate(FloEntity, NumberEntity):
    """Your own electricity rate at FLO; setting it also selects the custom rate.

    Past sessions keep their cost (FLO is asked not to recalculate them).
    """

    _attr_native_min_value = MIN_RATE
    _attr_native_max_value = MAX_RATE
    _attr_native_step = 10**-RATE_DECIMALS
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "custom_energy_rate")

    def _raw(self) -> Any:
        return self.coordinator.energy_rate.get(self._uid)

    @property
    def native_value(self) -> float | None:
        return custom_flat_rate(self._raw())

    @property
    def native_unit_of_measurement(self) -> str | None:
        currency = rate_currency(self._raw())
        return f"{currency}/{UnitOfEnergy.KILO_WATT_HOUR}" if currency else None

    async def async_set_native_value(self, value: float) -> None:
        rate = round(float(value), RATE_DECIMALS)
        if not MIN_RATE <= rate <= MAX_RATE:
            raise flo_validation_error("invalid_rate")
        await self._async_set_energy_rate(TARIFF_CUSTOM, rate)
