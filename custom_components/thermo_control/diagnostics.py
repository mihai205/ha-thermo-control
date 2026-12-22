"""Diagnostics."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import ThermoConfigEntry
from .const import CONF_EON_CONTRACT, CONF_EON_EMAIL, CONF_EON_PASSWORD
from .gas import GasTracker

TO_REDACT = {CONF_EON_CONTRACT, CONF_EON_EMAIL, CONF_EON_PASSWORD}


def _gas(gas: GasTracker | None) -> dict[str, Any] | None:
    if gas is None:
        return None
    return {
        "parameters": gas.model.theta,
        "covariance": gas.model.cov,
        "errors": gas.model.errors,
        "intervals": [
            {
                "start": i.start.when.isoformat(),
                "end": i.end.when.isoformat(),
                "m3": i.m3,
                "inputs": i.x,
                "sigma": i.sigma,
            }
            for i in gas.intervals
        ],
        "readings": len(gas.readings),
        "days": len(gas.days),
        "eon_last_sync": gas.eon.get("last_sync"),
        "eon_blocked": gas.eon.get("blocked", False),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ThermoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics."""
    coordinator = entry.runtime_data
    return {
        "config": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "boiler": {
            "heating": coordinator.boiler_heating,
            "any_demand": coordinator.any_demand,
            "lockout_remaining": coordinator.lockout_remaining,
        },
        "gas": _gas(coordinator.gas),
        "rooms": {
            room.subentry_id: {
                "name": room.name,
                "config": dict(entry.subentries[room.subentry_id].data),
                "target": room.target,
                "current": room.current,
                "preset": room.preset,
                "hvac_off": room.hvac_off,
                "demand": room.demand,
                "reason": room.reason,
                "window_open": room.window_open,
                "window_source": room.window_source,
                "drop_detection_active": room.drop_detection_active,
                "heating_seconds": room.heating_seconds_now(),
            }
            for room in coordinator.rooms.values()
        },
    }
