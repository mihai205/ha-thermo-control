# Thermo Control

Home Assistant custom integration for multi-room heating with thermostatic radiator valves (TRVs) and a boiler.

## Features

- Per-room virtual thermostat climate entity that averages multiple temperature sensors
- Hysteresis-based heat demand per room
- Window detection with configurable delay (no demand while a window is open)
- Fallback window detection from a sudden temperature drop when a room has no window sensor, or its sensors are unavailable
- Presets: comfort, eco, away, boost
- Optional Schedule helper that switches between comfort and eco
- Timed boost switch
- Boiler control with minimum on/off times (anti-short-cycle): demand is deferred rather than dropped
- Diagnostic sensors: demand reason, deficit, heating time today, rooms calling for heat, boiler lockout remaining, boiler on-time today
- Restores state after a Home Assistant restart

## Installation

### HACS

1. Open HACS → Custom repositories.
2. Add `https://git.moweb.ro/moweb/ha-thermo-control` with category **Integration**.
3. Install **Thermo Control** and restart Home Assistant.

### Manual

1. Copy `custom_components/thermo_control` to `/config/custom_components/`.
2. Restart Home Assistant.

## Configuration

1. Go to **Settings → Devices & services → Add integration** and choose **Thermo Control**.
2. Configure the hub options:
   - Boiler climate entity
   - Heat and idle temperatures
   - Minimum on and off times
   - Hysteresis
3. Add rooms with **Add room** (a subentry for each room):
   - Temperature sensors
   - TRVs
   - Window sensors and window delay
   - Temperature-drop window detection: drop, time span and pause duration (see below)
   - Optional Schedule helper
   - TRV heat and idle temperatures
   - Optional limited TRVs and their offset (see below)
   - Preset temperatures
   - Hysteresis
   - Boost duration in minutes

## How it works

**Room demand rules**

- Room is off or a window is open: no demand.
- Boost active: demand.
- Temperature ≤ target − hysteresis: demand.
- Temperature ≥ target: no demand.
- In between: keeps the previous demand state.

**Window detection without a sensor**

If a room has no window sensors, or none of them is reporting (all `unavailable`/`unknown`), the room watches its average temperature instead. If it falls by at least the configured drop (default 1.0 °C) within the configured time span (default 5 min), the window is treated as open and heating stops for the pause duration (default 15 min). After that, detection starts fresh from the current temperature. Set the drop to 0 to disable this.

- As soon as a window sensor reports `on`/`off` again, it takes over and any temperature-based detection is cleared.
- When a temperature sensor joins or leaves the average, detection restarts, so the jump in the mean is not mistaken for a drop.
- The climate entity's `window_source` attribute shows `sensor` or `temperature` while a window is considered open.

**TRV setpoint**

- Room has demand: TRV set to the heat temperature.
- Limited TRV (heating): set to target + offset (default 2 °C), never above the heat temperature. Use this for a radiator in a room with several that should not get as hot.
- Room satisfied: TRV set to target + 1.
- Otherwise: TRV set to the idle temperature.

## Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install pytest-homeassistant-custom-component ruff
pytest
```
