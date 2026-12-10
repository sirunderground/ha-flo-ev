"""Buttons for FLO."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities

# Send one command to FLO at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloChargeNowButton(coordinator, uid)]
    )


class FloChargeNowButton(FloEntity, ButtonEntity):
    """Bypass the charging schedule for the current session ("charge now")."""

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "charge_now")

    async def async_press(self) -> None:
        await self._async_command(
            self.coordinator.api.async_opt_out_restrictions(
                self.uid, ["PowerRestrictionSchedule"]
            )
        )
