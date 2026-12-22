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
- Optional gas estimate per day, month and room that learns from meter readings, with phone reminders and E.ON Romania sync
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
   - Radiator power (used only to split gas between rooms)
4. For gas, open **Configure → Gas estimate**, and optionally **Configure → E.ON account**.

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

## Gas estimate

`gas = hot water per day + boiler hours × burn rate`, where the burn rate grows with the share of radiators that are open. The boiler counts as on when its thermostat reports `heating`. The model starts from a physical guess and is refitted after every meter reading.

**Settings (Configure → Gas estimate)**

- *Radiators outside the configured rooms*: total watts of radiators Thermo Control does not manage, such as bathroom towel radiators.
- *PCS* and *price per kWh*: on the invoice; replaced by E.ON's values when connected.
- *Older heating history*: a heating-percentage sensor with long-term statistics (for example Tado's). It lets the model learn from E.ON readings that are older than Thermo Control.

**Meter readings**

- Type the number into `number.thermo_control_gas_meter_reading`, reply to the phone reminder, or call `thermo_control.add_gas_reading` (which also accepts a past time).
- A new reading within 12 hours replaces the previous one. `thermo_control.delete_last_gas_reading` removes the latest.
- Reminders repeat daily once a reading is due.

**How much to trust it**

- `Gas estimate expected error` is the model's own uncertainty. Its `last_actual_error` attribute compares the previous estimate with the real reading.
- Past days in the monthly figures are corrected to match the meter once a later reading exists. `Gas consumption` (for the Energy dashboard) only counts up, so it is not corrected backwards.
- Gas per room is a calculated share. A single meter cannot verify it.

**E.ON Romania**

Reads meter history, price, PCS and invoices once a day. E.ON has no official API: this uses the private one behind its website and may break. Estimated readings are ignored. The password is kept in Home Assistant's configuration and the session in `.storage`; both are left out of diagnostics. If E.ON asks for a new sign-in, syncing pauses and a repair notice appears.

## Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install pytest-homeassistant-custom-component ruff
pytest
```
