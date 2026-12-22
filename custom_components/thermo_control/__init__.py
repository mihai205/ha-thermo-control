"""Thermo Control integration."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_GAS_ENABLED, DOMAIN
from .coordinator import ThermoCoordinator
from .gas import GasTracker, gas_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

type ThermoConfigEntry = ConfigEntry[ThermoCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions."""

    def tracker() -> GasTracker:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if entry.runtime_data.gas is not None:
                return entry.runtime_data.gas
        raise ServiceValidationError("The gas estimate is not turned on in Thermo Control")

    async def add_reading(call: ServiceCall) -> None:
        tracker().add_reading(call.data["value"], call.data.get("time"))

    async def delete_reading(call: ServiceCall) -> None:
        tracker().delete_last_reading()

    hass.services.async_register(
        DOMAIN,
        "add_gas_reading",
        add_reading,
        vol.Schema({vol.Required("value"): vol.Coerce(float), vol.Optional("time"): cv.datetime}),
    )
    hass.services.async_register(DOMAIN, "delete_last_gas_reading", delete_reading, vol.Schema({}))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ThermoConfigEntry) -> bool:
    """Set up Thermo Control from a config entry."""
    coordinator = ThermoCoordinator(hass, entry)
    entry.runtime_data = coordinator
    if coordinator.conf.get(CONF_GAS_ENABLED):
        coordinator.gas = GasTracker(coordinator, coordinator.conf)
        await coordinator.gas.async_load()
        coordinator.gas.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(coordinator.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ThermoConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and entry.runtime_data.gas is not None:
        await entry.runtime_data.gas.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ThermoConfigEntry) -> None:
    """Delete stored gas data, including the E.ON session."""
    await gas_store(hass, entry.entry_id).async_remove()


async def _async_reload(hass: HomeAssistant, entry: ThermoConfigEntry) -> None:
    """Reload on options or subentry changes."""
    await hass.config_entries.async_reload(entry.entry_id)
