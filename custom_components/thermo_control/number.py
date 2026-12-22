"""Gas meter reading input."""

from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import ThermoConfigEntry
from .coordinator import ThermoCoordinator
from .entity import ThermoHubEntity
from .gas import GasTracker


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ThermoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the reading input."""
    coordinator = entry.runtime_data
    if coordinator.gas is not None:
        async_add_entities([GasMeterReading(coordinator, coordinator.gas)])


class GasMeterReading(ThermoHubEntity, NumberEntity):
    """Type the number on the meter here."""

    _attr_device_class = NumberDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_native_min_value = 0
    _attr_native_max_value = 999999
    _attr_native_step = 0.001
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: ThermoCoordinator, gas: GasTracker) -> None:
        """Initialise."""
        super().__init__(coordinator, "gas_meter_reading")
        self.gas = gas

    @property
    def native_value(self) -> float | None:
        """Latest reading."""
        last = self.gas.last_reading
        return None if last is None else last.value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Where the reading came from and whether a new one is due."""
        last = self.gas.last_reading
        return {
            "read_at": None if last is None else last.when.isoformat(),
            "source": None if last is None else last.source,
            "reading_due": self.gas.reading_due,
        }

    async def async_set_native_value(self, value: float) -> None:
        """Add a reading taken now."""
        self.gas.add_reading(value)
