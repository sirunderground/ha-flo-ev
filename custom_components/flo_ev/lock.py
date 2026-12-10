"""Restricted access (lock) for FLO."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities, flo_error
from .helpers import configurations, restricted_access

# Send one command to FLO at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloAccessLock(coordinator, uid)]
    )


class FloAccessLock(FloEntity, LockEntity):
    """Locked = restricted access on (only the owner's account can charge)."""

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "access")

    @property
    def is_locked(self) -> bool | None:
        return restricted_access(self.data)

    async def _set(self, restricted: bool) -> None:
        cfg = configurations(self.data)
        if not cfg:
            raise flo_error("no_configuration")
        current = cfg.get("restrictedAccess") or {}
        cfg["restrictedAccess"] = {"version": current.get("version", "1.0.0"), "value": restricted}
        await self._async_command(self.coordinator.api.async_set_configuration(self.uid, cfg))

    async def async_lock(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._set(False)
