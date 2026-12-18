"""Sensors for FLO."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from . import FloConfigEntry
from .coordinator import FloCoordinator, FloStationData
from .entity import FloEntity, async_setup_station_entities

# Read-only: all data comes from the coordinator.
PARALLEL_UPDATES = 0


def _num(value: Any) -> float | None:
    if isinstance(value, bool):  # True/False are not numbers here
        return None
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _active(d: FloStationData, *keys: str) -> float | None:
    """Value from the active session only (None when nothing is plugged in)."""
    if not d.active or not d.session:
        return None
    for key in keys:
        if (v := _num(d.session.get(key))) is not None:
            return v
    return None


def _power_kw(d: FloStationData) -> float | None:
    """kW from the active session (only called while a session is active)."""
    for key in ("power", "powerKw", "currentPower"):
        if (v := _num((d.session or {}).get(key))) is not None:
            return v
    amps, volts = _active(d, "amperage", "current"), _active(d, "voltage")
    if amps is None or volts is None:
        return None
    return round(amps * volts / 1000, 2)


def _energy_kwh(d: FloStationData) -> float | None:
    if not d.session:
        return None
    wh = _num(d.session.get("energyTransferredWh"))
    if wh is not None:
        return round(wh / 1000, 3)
    return _num(d.session.get("energyTransferredKwh") or d.session.get("energy"))


def _max_amps(d: FloStationData) -> float | None:
    connectors = (d.station.get("evse") or {}).get("connectors") or []
    return _num(connectors[0].get("maxAmperage")) if connectors else None


def _ts(value: Any) -> datetime | None:
    return dt_util.parse_datetime(value) if isinstance(value, str) else None


@dataclass(frozen=True, kw_only=True)
class FloSensorDescription(SensorEntityDescription):
    value_fn: Callable[[FloStationData], StateType | datetime]


SENSORS: tuple[FloSensorDescription, ...] = (
    FloSensorDescription(
        key="status",
        value_fn=lambda d: (d.station.get("evse") or {}).get("status"),
    ),
    FloSensorDescription(
        key="session_state",
        value_fn=lambda d: (d.session or {}).get("sessionState") if d.active else "Idle",
    ),
    FloSensorDescription(
        key="power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
        value_fn=lambda d: _power_kw(d) if d.active else 0.0,
    ),
    FloSensorDescription(
        key="current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        value_fn=lambda d: _active(d, "amperage", "current") if d.active else 0.0,
    ),
    FloSensorDescription(
        key="current_offered",
        entity_registry_enabled_default=False,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        value_fn=lambda d: _active(d, "amperageOffer", "amperageOffered"),
    ),
    FloSensorDescription(
        key="voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        value_fn=lambda d: _active(d, "voltage"),
    ),
    FloSensorDescription(
        key="session_energy",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=_energy_kwh,
    ),
    FloSensorDescription(
        key="max_current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_max_amps,
    ),
    FloSensorDescription(
        key="last_update",
        entity_registry_enabled_default=False,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _ts(d.station.get("lastUpdated")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: FloConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_setup_station_entities(
        coordinator, async_add_entities, lambda uid: [FloSensor(coordinator, uid, desc) for desc in SENSORS]
        + [FloHistorySensor(coordinator, uid, *spec) for spec in HISTORY_SENSORS]
        + [FloEnergyRateSensor(coordinator, uid)]
    )


class FloSensor(FloEntity, SensorEntity):
    entity_description: FloSensorDescription

    def __init__(self, coordinator: FloCoordinator, uid: str, desc: FloSensorDescription) -> None:
        super().__init__(coordinator, uid, desc.key)
        self.entity_description = desc

    @property
    def native_value(self) -> StateType | datetime:
        return self.entity_description.value_fn(self.data)


# (translation key, summary block, field) for the history-import summary
# (coordinator.history[uid]["summary"], filled by history.py).
HISTORY_SENSORS: tuple[tuple[str, str, str], ...] = (
    ("energy_31_days", "last31Days", "energyTransferredWh"),
    ("energy_12_months", "last12Months", "energyTransferredWh"),
    ("cost_31_days", "last31Days", "energyCost"),
    ("cost_12_months", "last12Months", "energyCost"),
)


class FloHistorySensor(FloEntity, SensorEntity):
    """Energy or cost totals from FLO's session history summary.

    These are rolling windows (last 31 days, last 12 months): they go down when old
    sessions leave the window, so they have no state class. A TOTAL state class
    would make Home Assistant record those drops as negative consumption.
    """

    def __init__(self, coordinator: FloCoordinator, uid: str, key: str, block: str, field: str) -> None:
        super().__init__(coordinator, uid, key)
        self._block = block
        self._field = field
        self._is_energy = field == "energyTransferredWh"
        if self._is_energy:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_suggested_display_precision = 1
        else:
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_suggested_display_precision = 2

    def _summary_block(self) -> dict[str, Any]:
        history = self.coordinator.history.get(self._uid) or {}
        return ((history.get("summary") or {}).get(self._block)) or {}

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self._is_energy:
            return UnitOfEnergy.KILO_WATT_HOUR
        return self._summary_block().get("currency")

    @property
    def native_value(self) -> float | None:
        value = _num(self._summary_block().get(self._field))
        if value is None:
            return None
        return round(value / 1000, 3) if self._is_energy else round(value, 2)


def _regional(raw: dict[str, Any]) -> dict[str, Any]:
    regional = raw.get("regionalTariff")
    return regional if isinstance(regional, dict) else {}


def energy_rate(raw: Any) -> tuple[float | None, str | None]:
    """(rate per kWh, currency) FLO uses for cost estimates, from GET energyRate.

    activeTariffType says which rate is in use: "CustomFlat" for the rate entered in
    the FLO app, otherwise the regional utility rate. Another custom tariff type
    (not seen yet) gives no value rather than a rate FLO isn't using, and so does a
    rate without a currency (the unit would be missing).
    """
    if not isinstance(raw, dict):
        return None, None
    regional = _regional(raw)
    tariff = raw.get("activeTariffType")
    if tariff == "CustomFlat":
        rate = _num(raw.get("customFlatRate"))
        currency = raw.get("customFlatRateCurrency") or regional.get("currency")
    elif isinstance(tariff, str) and tariff.startswith("Custom"):
        return None, None
    else:
        rate, currency = _num(regional.get("rate")), regional.get("currency")
    if rate is None or not isinstance(currency, str) or not currency.strip():
        return None, None
    return rate, currency.strip()


class FloEnergyRateSensor(FloEntity, SensorEntity):
    """Electricity rate FLO uses to estimate charging costs (refreshed every 6 hours).

    Usable as the price entity of the charger in the Energy dashboard.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: FloCoordinator, uid: str) -> None:
        super().__init__(coordinator, uid, "energy_rate")

    def _raw(self) -> Any:
        return self.coordinator.energy_rate.get(self._uid)

    @property
    def native_value(self) -> float | None:
        return energy_rate(self._raw())[0]

    @property
    def native_unit_of_measurement(self) -> str | None:
        currency = energy_rate(self._raw())[1]
        return f"{currency}/{UnitOfEnergy.KILO_WATT_HOUR}" if currency else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        raw = self._raw()
        if not isinstance(raw, dict):
            return None
        return {
            "tariff_type": raw.get("activeTariffType"),
            "custom_flat_rate": _num(raw.get("customFlatRate")),
            "regional_rate": _num(_regional(raw).get("rate")),
        }
