"""Switches for FLO: charging on/off and the charging schedule."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities, flo_error
from .helpers import evse_id, is_charging, schedule

# Send one command to FLO at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloChargingSwitch(coordinator, uid), FloScheduleSwitch(coordinator, uid)]
    )


class FloChargingSwitch(FloEntity, SwitchEntity):
    """Start/stop the charging session (needs a plugged-in vehicle)."""

    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "charging_control")

    @property
    def is_on(self) -> bool:
        return is_charging(self.data)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_command(
            self.coordinator.api.async_start_session(self.uid, evse_id(self.data))
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_command(self.coordinator.api.async_stop_session(self.uid))


class FloScheduleSwitch(FloEntity, SwitchEntity):
    """Enable/disable the charging schedule (which also carries the current limit)."""

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "schedule")

    @property
    def is_on(self) -> bool | None:
        sched = schedule(self.data)
        return None if sched is None else bool(sched.get("isEnabled"))

    async def _set(self, enabled: bool) -> None:
        sched = schedule(self.data)
        if sched is None:
            raise flo_error("no_schedule")
        sched["isEnabled"] = enabled
        await self._async_command(self.coordinator.api.async_set_schedule(self.uid, sched))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
