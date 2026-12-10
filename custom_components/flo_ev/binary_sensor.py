"""Binary sensors for FLO."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import FloConfigEntry
from .coordinator import FloStationData
from .coordinator import FloCoordinator
from .entity import FloEntity, async_setup_station_entities

# Read-only: all data comes from the coordinator.
PARALLEL_UPDATES = 0


def _evse_status(d: FloStationData) -> str | None:
    return (d.station.get("evse") or {}).get("status")



@dataclass(frozen=True, kw_only=True)
class FloBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[FloStationData], bool | None]


BINARY_SENSORS: tuple[FloBinaryDescription, ...] = (
    FloBinaryDescription(
        key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.station.get("connectionStatus") == "Online",
    ),
    FloBinaryDescription(
        key="vehicle_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=lambda d: d.active or _evse_status(d) in ("Charging", "Occupied", "Preparing", "SuspendedEV", "SuspendedEVSE", "Finishing"),
    ),
    FloBinaryDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda d: _evse_status(d) == "Charging"
        or (d.active and (d.session or {}).get("sessionState") == "Charging"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloBinarySensor(coordinator, uid, desc) for desc in BINARY_SENSORS]
    )


class FloBinarySensor(FloEntity, BinarySensorEntity):
    entity_description: FloBinaryDescription

    def __init__(self, coordinator: FloCoordinator, uid: str, desc: FloBinaryDescription) -> None:
        super().__init__(coordinator, uid, desc.key)
        self.entity_description = desc

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.data)
