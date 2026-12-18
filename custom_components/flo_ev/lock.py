"""Restricted access (lock) for FLO."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities, flo_error
from .api import FloCommandError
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
        setting = {"version": current.get("version", "1.0.0"), "value": restricted}
        await self._async_command(self._send(cfg, setting))

    async def _send(self, cfg: dict[str, Any], setting: dict[str, Any]) -> None:
        """Send only the access setting, so the charger doesn't re-apply every setting
        (which restarted a charging session). Fall back to the full set, as the FLO
        app sends it, if FLO refuses a partial body."""
        api = self.coordinator.api
        try:
            await api.async_set_configuration(self.uid, {"restrictedAccess": setting})
        except FloCommandError as err:
            if err.status not in (400, 422):
                raise
            await api.async_set_configuration(self.uid, {**cfg, "restrictedAccess": setting})

    async def async_lock(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._set(False)
