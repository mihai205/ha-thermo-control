"""Config flow."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .const import (
    CONF_AWAY_TEMP,
    CONF_BOILER_CLIMATE,
    CONF_BOILER_HEAT_TEMP,
    CONF_BOILER_IDLE_TEMP,
    CONF_BOOST_MINUTES,
    CONF_COMFORT_TEMP,
    CONF_DEFAULT_HYSTERESIS,
    CONF_ECO_TEMP,
    CONF_EON_CONTRACT,
    CONF_EON_EMAIL,
    CONF_EON_PASSWORD,
    CONF_GAS_ENABLED,
    CONF_GAS_HISTORY_SENSOR,
    CONF_GAS_NOTIFY,
    CONF_GAS_PCS,
    CONF_GAS_PRICE,
    CONF_GAS_REMINDER_DAYS,
    CONF_GAS_REMINDER_TIME,
    CONF_HYSTERESIS,
    CONF_LIMITED_TRV_OFFSET,
    CONF_LIMITED_TRVS,
    CONF_MIN_OFF_MINUTES,
    CONF_MIN_ON_MINUTES,
    CONF_NAME,
    CONF_RADIATOR_POWER,
    CONF_SCHEDULE,
    CONF_TEMP_SENSORS,
    CONF_TRV_HEAT_TEMP,
    CONF_TRV_IDLE_TEMP,
    CONF_TRVS,
    CONF_UNCONTROLLED_POWER,
    CONF_WINDOW_DELAY,
    CONF_WINDOW_DROP_HOLD_MINUTES,
    CONF_WINDOW_DROP_MINUTES,
    CONF_WINDOW_DROP_THRESHOLD,
    CONF_WINDOW_SENSORS,
    DATA_EON_TOKEN,
    DEFAULT_AWAY_TEMP,
    DEFAULT_BOILER_HEAT_TEMP,
    DEFAULT_BOILER_IDLE_TEMP,
    DEFAULT_BOOST_MINUTES,
    DEFAULT_COMFORT_TEMP,
    DEFAULT_ECO_TEMP,
    DEFAULT_GAS_PCS,
    DEFAULT_GAS_REMINDER_DAYS,
    DEFAULT_GAS_REMINDER_TIME,
    DEFAULT_HYSTERESIS,
    DEFAULT_LIMITED_TRV_OFFSET,
    DEFAULT_MIN_OFF_MINUTES,
    DEFAULT_MIN_ON_MINUTES,
    DEFAULT_RADIATOR_POWER,
    DEFAULT_TRV_HEAT_TEMP,
    DEFAULT_TRV_IDLE_TEMP,
    DEFAULT_WINDOW_DELAY,
    DEFAULT_WINDOW_DROP_HOLD_MINUTES,
    DEFAULT_WINDOW_DROP_MINUTES,
    DEFAULT_WINDOW_DROP_THRESHOLD,
    DOMAIN,
    SUBENTRY_ROOM,
)
from .eon import EonAuthError, EonClient, EonError, EonSecondFactorRequired

_LOGGER = logging.getLogger(__name__)


def _num(low: float, high: float, step: float | str, unit: str | None = None):
    return NumberSelector(
        NumberSelectorConfig(
            min=low,
            max=high,
            step=step,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _hub_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Optional(CONF_BOILER_CLIMATE): EntitySelector(
                EntitySelectorConfig(domain="climate")
            ),
            vol.Required(
                CONF_BOILER_HEAT_TEMP,
                default=defaults.get(CONF_BOILER_HEAT_TEMP, DEFAULT_BOILER_HEAT_TEMP),
            ): _num(5, 35, 0.5, "°C"),
            vol.Required(
                CONF_BOILER_IDLE_TEMP,
                default=defaults.get(CONF_BOILER_IDLE_TEMP, DEFAULT_BOILER_IDLE_TEMP),
            ): _num(5, 35, 0.5, "°C"),
            vol.Required(
                CONF_MIN_ON_MINUTES,
                default=defaults.get(CONF_MIN_ON_MINUTES, DEFAULT_MIN_ON_MINUTES),
            ): _num(0, 120, 1, "min"),
            vol.Required(
                CONF_MIN_OFF_MINUTES,
                default=defaults.get(CONF_MIN_OFF_MINUTES, DEFAULT_MIN_OFF_MINUTES),
            ): _num(0, 120, 1, "min"),
            vol.Required(
                CONF_DEFAULT_HYSTERESIS,
                default=defaults.get(CONF_DEFAULT_HYSTERESIS, DEFAULT_HYSTERESIS),
            ): _num(0, 5, 0.1, "°C"),
        }
    )


def _gas_schema(notify_services: list[str]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_GAS_ENABLED, default=False): BooleanSelector(),
            vol.Required(CONF_UNCONTROLLED_POWER, default=0): _num(0, 20000, 50, "W"),
            vol.Required(CONF_GAS_REMINDER_DAYS, default=DEFAULT_GAS_REMINDER_DAYS): _num(
                0, 90, 1, "d"
            ),
            vol.Required(CONF_GAS_REMINDER_TIME, default=DEFAULT_GAS_REMINDER_TIME): TimeSelector(),
            vol.Optional(CONF_GAS_NOTIFY): SelectSelector(
                SelectSelectorConfig(options=notify_services, multiple=True, custom_value=True)
            ),
            vol.Required(CONF_GAS_PCS, default=DEFAULT_GAS_PCS): _num(8, 13, 0.001, "kWh/m³"),
            vol.Optional(CONF_GAS_PRICE): _num(0, 5, "any", "/kWh"),
            vol.Optional(CONF_GAS_HISTORY_SENSOR): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
        }
    )


def _room_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NAME): TextSelector(),
            vol.Required(CONF_TEMP_SENSORS): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="temperature", multiple=True)
            ),
            vol.Required(CONF_TRVS): EntitySelector(
                EntitySelectorConfig(domain="climate", multiple=True)
            ),
            vol.Required(CONF_RADIATOR_POWER, default=DEFAULT_RADIATOR_POWER): _num(
                100, 20000, 50, "W"
            ),
            vol.Optional(CONF_LIMITED_TRVS): EntitySelector(
                EntitySelectorConfig(domain="climate", multiple=True)
            ),
            vol.Required(CONF_LIMITED_TRV_OFFSET, default=DEFAULT_LIMITED_TRV_OFFSET): _num(
                0, 10, 0.5, "°C"
            ),
            vol.Optional(CONF_WINDOW_SENSORS): EntitySelector(
                EntitySelectorConfig(domain="binary_sensor", multiple=True)
            ),
            vol.Required(CONF_WINDOW_DELAY, default=DEFAULT_WINDOW_DELAY): _num(0, 600, 1, "s"),
            vol.Required(CONF_WINDOW_DROP_THRESHOLD, default=DEFAULT_WINDOW_DROP_THRESHOLD): _num(
                0, 5, 0.1, "°C"
            ),
            vol.Required(CONF_WINDOW_DROP_MINUTES, default=DEFAULT_WINDOW_DROP_MINUTES): _num(
                1, 60, 1, "min"
            ),
            vol.Required(
                CONF_WINDOW_DROP_HOLD_MINUTES, default=DEFAULT_WINDOW_DROP_HOLD_MINUTES
            ): _num(1, 120, 1, "min"),
            vol.Optional(CONF_SCHEDULE): EntitySelector(EntitySelectorConfig(domain="schedule")),
            vol.Required(CONF_TRV_HEAT_TEMP, default=DEFAULT_TRV_HEAT_TEMP): _num(5, 35, 0.5, "°C"),
            vol.Required(CONF_TRV_IDLE_TEMP, default=DEFAULT_TRV_IDLE_TEMP): _num(5, 35, 0.5, "°C"),
            vol.Required(CONF_COMFORT_TEMP, default=DEFAULT_COMFORT_TEMP): _num(5, 30, 0.5, "°C"),
            vol.Required(CONF_ECO_TEMP, default=DEFAULT_ECO_TEMP): _num(5, 30, 0.5, "°C"),
            vol.Required(CONF_AWAY_TEMP, default=DEFAULT_AWAY_TEMP): _num(5, 30, 0.5, "°C"),
            vol.Optional(CONF_HYSTERESIS): _num(0, 5, 0.1, "°C"),
            vol.Required(CONF_BOOST_MINUTES, default=DEFAULT_BOOST_MINUTES): _num(1, 480, 1, "min"),
        }
    )


class ThermoControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """Hub config flow."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Room subentries."""
        return {SUBENTRY_ROOM: RoomSubentryFlow}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options flow."""
        return ThermoControlOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create the hub."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Thermo Control", data=user_input)
        return self.async_show_form(step_id="user", data_schema=_hub_schema())


class ThermoControlOptionsFlow(OptionsFlow):
    """Edit hub settings."""

    def __init__(self) -> None:
        """Initialise."""
        self._account: dict[str, str] = {}
        self._client: EonClient | None = None
        self._second_factor: EonSecondFactorRequired | None = None
        self._contracts: dict[str, str] = {}

    @property
    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    def _save(self, schema: vol.Schema | None, changes: dict[str, Any]) -> ConfigFlowResult:
        """Save one section and keep the others. Fields left empty are cleared."""
        cleared = {str(key): None for key in schema.schema} if schema else {}
        return self.async_create_entry(data={**self.config_entry.options, **cleared, **changes})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose what to edit."""
        return self.async_show_menu(step_id="init", menu_options=["heating", "gas", "eon"])

    async def async_step_heating(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit heating options."""
        current = self._current
        schema = _hub_schema(current)
        if user_input is not None:
            return self._save(schema, user_input)
        return self.async_show_form(
            step_id="heating", data_schema=self.add_suggested_values_to_schema(schema, current)
        )

    async def async_step_gas(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit the gas estimate."""
        services = sorted(
            name
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith("mobile_app_")
        )
        schema = _gas_schema(services)
        if user_input is not None:
            return self._save(schema, user_input)
        return self.async_show_form(
            step_id="gas", data_schema=self.add_suggested_values_to_schema(schema, self._current)
        )

    async def async_step_eon(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in to E.ON; an empty e-mail disconnects."""
        errors: dict[str, str] = {}
        if user_input is not None:
            email = user_input.get(CONF_EON_EMAIL, "").strip()
            if not email:
                return self._save(
                    None,
                    {CONF_EON_EMAIL: None, CONF_EON_PASSWORD: None, CONF_EON_CONTRACT: None},
                )
            self._account = {
                CONF_EON_EMAIL: email,
                CONF_EON_PASSWORD: user_input.get(CONF_EON_PASSWORD, ""),
            }
            self._client = EonClient(
                async_get_clientsession(self.hass), email, self._account[CONF_EON_PASSWORD]
            )
            try:
                await self._client.login()
                return await self._contract_step()
            except EonSecondFactorRequired as err:
                self._second_factor = err
                return await self.async_step_eon_code()
            except EonAuthError:
                errors["base"] = "invalid_auth"
            except EonError as err:
                _LOGGER.warning("E.ON sign-in: %s", err)
                errors["base"] = "cannot_connect"
        schema = vol.Schema(
            {
                vol.Optional(CONF_EON_EMAIL): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.EMAIL)
                ),
                vol.Optional(CONF_EON_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        suggested = {CONF_EON_EMAIL: self._current.get(CONF_EON_EMAIL) or ""}
        return self.async_show_form(
            step_id="eon",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or suggested),
            errors=errors,
        )

    async def async_step_eon_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter the code E.ON sent."""
        assert self._client is not None and self._second_factor is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._client.finish_login(
                    self._second_factor.session_id, user_input["code"].strip()
                )
                return await self._contract_step()
            except EonAuthError:
                errors["base"] = "invalid_code"
            except EonError as err:
                _LOGGER.warning("E.ON sign-in: %s", err)
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="eon_code",
            data_schema=vol.Schema({vol.Required("code"): TextSelector()}),
            description_placeholders={"recipient": self._second_factor.recipient},
            errors=errors,
        )

    async def _contract_step(self) -> ConfigFlowResult:
        assert self._client is not None
        self._contracts = await self._client.gas_contracts()
        if not self._contracts:
            return self.async_abort(reason="no_gas_contract")
        if len(self._contracts) == 1:
            return self._finish_eon(next(iter(self._contracts)))
        return await self.async_step_eon_contract()

    async def async_step_eon_contract(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between several gas contracts."""
        if user_input is not None:
            return self._finish_eon(user_input[CONF_EON_CONTRACT])
        return self.async_show_form(
            step_id="eon_contract",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EON_CONTRACT): SelectSelector(
                        SelectSelectorConfig(options=list(self._contracts))
                    )
                }
            ),
        )

    def _finish_eon(self, contract: str) -> ConfigFlowResult:
        assert self._client is not None
        self.hass.data[DATA_EON_TOKEN] = self._client.token
        changes = {**self._account, CONF_EON_CONTRACT: contract, CONF_GAS_ENABLED: True}
        if all(self.config_entry.options.get(key) == value for key, value in changes.items()):
            # Same account signed in again: nothing changed, so reload to use the new session.
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return self._save(None, changes)


class RoomSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a room."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a room."""
        if user_input is not None:
            return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)
        return self.async_show_form(step_id="user", data_schema=_room_schema())

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Reconfigure a room."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title=user_input[CONF_NAME],
                data=user_input,
            )
        schema = self.add_suggested_values_to_schema(_room_schema(), subentry.data)
        return self.async_show_form(step_id="reconfigure", data_schema=schema)
