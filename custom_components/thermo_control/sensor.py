"""Sensors."""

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
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import ThermoConfigEntry
from .const import REASONS, SUBENTRY_ROOM
from .coordinator import Room, ThermoCoordinator
from .entity import ThermoHubEntity, ThermoRoomEntity
from .gas import GasTracker


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ThermoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            RoomsCallingSensor(coordinator),
            BoilerLockoutSensor(coordinator),
            BoilerOnTimeSensor(coordinator),
        ]
    )
    gas = coordinator.gas
    if gas is not None:
        async_add_entities(
            GasSensor(coordinator, gas, description)
            for description in GAS_SENSORS
            if description.key != "gas_last_invoice" or gas.eon_enabled
        )
    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_ROOM:
            continue
        room = coordinator.rooms[subentry.subentry_id]
        async_add_entities(
            [
                DemandReasonSensor(coordinator, room),
                TemperatureDeficitSensor(coordinator, room),
                HeatingTimeSensor(coordinator, room),
            ],
            config_subentry_id=subentry.subentry_id,
        )
        if gas is not None:
            async_add_entities(
                [RoomGasSensor(coordinator, room, gas, month) for month in (False, True)],
                config_subentry_id=subentry.subentry_id,
            )


class DemandReasonSensor(ThermoRoomEntity, SensorEntity):
    """Why the room does/doesn't demand."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = REASONS

    def __init__(self, coordinator: ThermoCoordinator, room: Room) -> None:
        """Initialise."""
        super().__init__(coordinator, room, "demand_reason")

    @property
    def native_value(self) -> str:
        """Reason."""
        return self.room.reason


class TemperatureDeficitSensor(ThermoRoomEntity, SensorEntity):
    """Target minus current."""

    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: ThermoCoordinator, room: Room) -> None:
        """Initialise."""
        super().__init__(coordinator, room, "temperature_deficit")

    @property
    def native_value(self) -> float | None:
        """Deficit."""
        return self.room.deficit


def _restore_seconds(last_state, today: str) -> float | None:
    """Parse a restored minutes value, only if from today."""
    if last_state is None or last_state.attributes.get("date") != today:
        return None
    try:
        return float(last_state.state) * 60
    except (TypeError, ValueError):
        return None


class HeatingTimeSensor(ThermoRoomEntity, SensorEntity, RestoreEntity):
    """Heating minutes today."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: ThermoCoordinator, room: Room) -> None:
        """Initialise."""
        super().__init__(coordinator, room, "heating_time_today")

    async def async_added_to_hass(self) -> None:
        """Restore today's total."""
        await super().async_added_to_hass()
        seconds = _restore_seconds(
            await self.async_get_last_state(), dt_util.now().date().isoformat()
        )
        if seconds is not None:
            self.room.heating_seconds = seconds

    @property
    def native_value(self) -> float:
        """Minutes."""
        return round(self.room.heating_seconds_now() / 60, 1)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Date marker used for restore."""
        return {"date": dt_util.now().date().isoformat()}


class RoomsCallingSensor(ThermoHubEntity, SensorEntity):
    """Number of rooms demanding heat."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: ThermoCoordinator) -> None:
        """Initialise."""
        super().__init__(coordinator, "rooms_calling")

    @property
    def native_value(self) -> int:
        """Count."""
        return len(self.coordinator.rooms_calling)

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """Names."""
        return {"rooms": [room.name for room in self.coordinator.rooms_calling]}


class BoilerLockoutSensor(ThermoHubEntity, SensorEntity):
    """Seconds until boiler can switch."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS

    def __init__(self, coordinator: ThermoCoordinator) -> None:
        """Initialise."""
        super().__init__(coordinator, "boiler_lockout_remaining")

    @property
    def native_value(self) -> int:
        """Remaining seconds."""
        return round(self.coordinator.lockout_remaining)


class BoilerOnTimeSensor(ThermoHubEntity, SensorEntity, RestoreEntity):
    """Boiler minutes on today."""

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: ThermoCoordinator) -> None:
        """Initialise."""
        super().__init__(coordinator, "boiler_on_time_today")

    async def async_added_to_hass(self) -> None:
        """Restore today's total."""
        await super().async_added_to_hass()
        seconds = _restore_seconds(
            await self.async_get_last_state(), dt_util.now().date().isoformat()
        )
        if seconds is not None:
            self.coordinator.boiler_seconds = seconds

    @property
    def native_value(self) -> float:
        """Minutes."""
        return round(self.coordinator.boiler_seconds_now() / 60, 1)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Date marker used for restore."""
        return {"date": dt_util.now().date().isoformat()}


@dataclass(frozen=True, kw_only=True)
class GasSensorDescription(SensorEntityDescription):
    """Describes a gas sensor."""

    value: Callable[[GasTracker], float | None]
    attributes: Callable[[GasTracker], dict[str, Any]] | None = None
    monthly: bool = False
    daily: bool = False
    money: bool = False


def _cost(gas: GasTracker, m3: float | None) -> float | None:
    if m3 is None or gas.price is None:
        return None
    return m3 * gas.pcs * gas.price


def _rounded(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _today_details(gas: GasTracker) -> dict[str, Any]:
    snap = gas.snapshot
    return {
        "hot_water": round(snap.hot_water_today, 2),
        "other_radiators": round(snap.other_radiators_today, 2),
    }


def _model_details(gas: GasTracker) -> dict[str, Any]:
    model = gas.model
    recent = [abs(error) for error in model.errors[-8:]]
    return {
        "periods_learned": model.intervals_used,
        "last_actual_error": round(model.errors[-1] * 100, 1) if model.errors else None,
        "average_actual_error": round(sum(recent) / len(recent) * 100, 1) if recent else None,
        "hot_water_per_day": round(model.hot_water(1), 2),
        "burn_rate_per_hour": round(model.predict((0.0, 1.0, 0.0)), 2),
        "eon_last_sync": gas.eon.get("last_sync"),
    }


def _last_invoice(gas: GasTracker) -> dict[str, Any]:
    return (gas.eon.get("invoices") or [{}])[-1]


def _invoice_details(gas: GasTracker) -> dict[str, Any]:
    invoices = gas.eon.get("invoices") or []
    return {
        "date": _last_invoice(gas).get("date"),
        "last_12_months": round(sum(i["amount"] for i in invoices), 2),
    }


_M3 = UnitOfVolume.CUBIC_METERS

GAS_SENSORS: tuple[GasSensorDescription, ...] = (
    GasSensorDescription(
        key="gas_consumption",
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=_M3,
        suggested_display_precision=1,
        value=lambda gas: round(gas.total, 3),
    ),
    GasSensorDescription(
        key="gas_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=0,
        monthly=True,
        value=lambda gas: gas.snapshot.month * gas.pcs,
    ),
    GasSensorDescription(
        key="gas_today",
        device_class=SensorDeviceClass.GAS,
        native_unit_of_measurement=_M3,
        suggested_display_precision=1,
        daily=True,
        value=lambda gas: gas.snapshot.today,
        attributes=_today_details,
    ),
    GasSensorDescription(
        key="gas_month",
        device_class=SensorDeviceClass.GAS,
        native_unit_of_measurement=_M3,
        suggested_display_precision=0,
        monthly=True,
        value=lambda gas: gas.snapshot.month,
    ),
    GasSensorDescription(
        key="gas_forecast",
        native_unit_of_measurement=_M3,
        suggested_display_precision=0,
        value=lambda gas: gas.snapshot.forecast,
        attributes=lambda gas: {"cost": _rounded(_cost(gas, gas.snapshot.forecast))},
    ),
    GasSensorDescription(
        key="gas_cost_month",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        monthly=True,
        money=True,
        value=lambda gas: _cost(gas, gas.snapshot.month),
        attributes=lambda gas: {"price_per_kwh": gas.price, "pcs": gas.pcs},
    ),
    GasSensorDescription(
        key="gas_meter_estimate",
        native_unit_of_measurement=_M3,
        suggested_display_precision=1,
        value=lambda gas: gas.snapshot.meter,
    ),
    GasSensorDescription(
        key="gas_expected_error",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value=lambda gas: None if gas.snapshot.error is None else gas.snapshot.error * 100,
        attributes=_model_details,
    ),
    GasSensorDescription(
        key="gas_last_invoice",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        money=True,
        value=lambda gas: _last_invoice(gas).get("amount"),
        attributes=_invoice_details,
    ),
)


def _period_start(month: bool) -> datetime:
    today = dt_util.now().date()
    return dt_util.start_of_local_day(today.replace(day=1) if month else today)


class GasSensor(ThermoHubEntity, SensorEntity):
    """A gas estimate."""

    entity_description: GasSensorDescription

    def __init__(
        self, coordinator: ThermoCoordinator, gas: GasTracker, description: GasSensorDescription
    ) -> None:
        """Initialise."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self.gas = gas
        if description.monthly or description.daily:
            # TOTAL, not increasing: a meter reading can correct the figure downwards.
            self._attr_state_class = SensorStateClass.TOTAL
        if description.money:
            self._attr_native_unit_of_measurement = gas.currency

    @property
    def native_value(self) -> float | None:
        """Value."""
        return _rounded(self.entity_description.value(self.gas), 3)

    @property
    def last_reset(self) -> datetime | None:
        """Start of the day or month."""
        if self.entity_description.monthly or self.entity_description.daily:
            return _period_start(self.entity_description.monthly)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Details."""
        details = self.entity_description.attributes
        return None if details is None else details(self.gas)


class RoomGasSensor(ThermoRoomEntity, SensorEntity):
    """The room's share of the heating gas."""

    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = _M3
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 1

    def __init__(
        self, coordinator: ThermoCoordinator, room: Room, gas: GasTracker, month: bool
    ) -> None:
        """Initialise."""
        super().__init__(coordinator, room, "room_gas_month" if month else "room_gas_today")
        self.gas = gas
        self.month = month

    @property
    def native_value(self) -> float:
        """Value."""
        snap = self.gas.snapshot
        rooms = snap.rooms_month if self.month else snap.rooms_today
        return round(rooms.get(self.room.subentry_id, 0.0), 3)

    @property
    def last_reset(self) -> datetime:
        """Start of the day or month."""
        return _period_start(self.month)


__all__ = ["Callable"]
