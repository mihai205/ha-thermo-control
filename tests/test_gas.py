"""Gas tracker, entity and E.ON tests."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.thermo_control.const import DOMAIN
from custom_components.thermo_control.diagnostics import async_get_config_entry_diagnostics
from custom_components.thermo_control.gas import NOTIFY_ACTION

from .test_integration import HUB, setup, tick

GAS = {**HUB, "gas_enabled": True, "uncontrolled_radiator_power": 1200, "gas_price": 0.3}
EON = {**GAS, "eon_email": "a@b.ro", "eon_password": "secret", "eon_contract": "0021"}
API = "https://api2.eon.ro"
READING = "number.thermo_control_gas_meter_reading"


@pytest.fixture(autouse=True)
async def fixed_time(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Bucharest")
    freezer.move_to("2026-12-10 10:00:00+00:00")


def value(hass, name):
    return float(hass.states.get(f"sensor.thermo_control_{name}").state)


async def enter(hass, number):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": READING, "value": number}, blocking=True
    )


async def run(hass, freezer, hours):
    for _ in range(int(hours * 12)):
        await tick(hass, freezer, 300)


async def test_off_by_default(hass: HomeAssistant):
    await setup(hass)
    assert hass.states.get(READING) is None
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "add_gas_reading", {"value": 1}, blocking=True)


async def test_counts_while_boiler_heats(hass: HomeAssistant, freezer):
    await setup(hass, hub=GAS)
    await run(hass, freezer, 2)
    burned = value(hass, "gas_consumption")
    assert 0.9 < burned < 3
    assert value(hass, "gas_today") > 0
    assert float(hass.states.get("sensor.living_heating_gas_today").state) > 0
    assert value(hass, "gas_cost_this_month") == pytest.approx(
        value(hass, "gas_this_month") * 10.6 * 0.3, rel=0.01
    )
    # The thermostat says it is not heating, although we asked for heat.
    hass.states.async_set("climate.boiler", "heat", {"temperature": 24, "hvac_action": "idle"})
    await hass.async_block_till_done()
    before = value(hass, "gas_consumption")
    await run(hass, freezer, 2)
    assert value(hass, "gas_consumption") - before < 0.1


async def test_readings_teach_and_persist(hass: HomeAssistant, freezer):
    entry, _ = await setup(hass, hub=GAS)
    await enter(hass, 1000)
    await run(hass, freezer, 48)
    guess = value(hass, "estimated_gas_meter")
    await enter(hass, 1050)
    gas = entry.runtime_data.gas
    assert gas.model.intervals_used == 1
    assert value(hass, "estimated_gas_meter") == pytest.approx(1050, abs=0.01)
    assert abs(gas.model.predict(gas.intervals[0].x) - 50) < abs(guess - 1050)

    # past days now add up to the meter; the running total never goes down
    total = value(hass, "gas_consumption")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert value(hass, "gas_consumption") >= total
    assert float(hass.states.get(READING).state) == 1050
    assert entry.runtime_data.gas.model.intervals_used == 1


async def test_bad_readings_rejected_and_typo_replaced(hass: HomeAssistant, freezer):
    entry, _ = await setup(hass, hub=GAS)
    await enter(hass, 1000)
    await run(hass, freezer, 24)
    for wrong in (999, 10100):
        with pytest.raises(ServiceValidationError):
            await enter(hass, wrong)
    await enter(hass, 1012)
    await enter(hass, 1011)
    assert [r.value for r in entry.runtime_data.gas.readings] == [1000, 1011]
    await hass.services.async_call(DOMAIN, "delete_last_gas_reading", {}, blocking=True)
    assert [r.value for r in entry.runtime_data.gas.readings] == [1000]


async def test_reminder_and_reply(hass: HomeAssistant, freezer):
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    entry, _ = await setup(hass, hub={**GAS, "gas_notify": ["mobile_app_phone"]})
    freezer.move_to("2026-12-10 17:00:00+00:00")  # 19:00 in Bucharest
    await tick(hass, freezer, 0)
    assert len(sent) == 1
    assert sent[0].data["data"]["actions"][0]["action"] == NOTIFY_ACTION

    hass.bus.async_fire(
        "mobile_app_notification_action", {"action": NOTIFY_ACTION, "reply_text": "oops"}
    )
    await hass.async_block_till_done()
    assert "not saved" in sent[1].data["message"]
    hass.bus.async_fire(
        "mobile_app_notification_action", {"action": NOTIFY_ACTION, "reply_text": "1234,5"}
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.gas.last_reading.value == 1234.5
    assert "Saved" in sent[2].data["message"]

    for day, expected in ((16, 3), (17, 4)):
        freezer.move_to(f"2026-12-{day} 17:00:00+00:00")
        await tick(hass, freezer, 0)
        assert len(sent) == expected


def mock_eon(aioclient_mock, login=None):
    login = login or {"json": {"accessToken": "tok", "expiresIn": 3600}}
    aioclient_mock.post(f"{API}/users/v1/userauth/login", **login)
    aioclient_mock.get(
        f"{API}/partners/v2/account-contracts/list",
        json=[
            {"accountContract": "0021", "utilityType": "02"},
            {"accountContract": "0022", "utilityType": "01"},
        ],
    )
    aioclient_mock.get(
        f"{API}/partners/v2/account-contracts/0021",
        json={"supplierAndDistributionPrice": {"contractualPriceWithVat": 0.31, "pcs": "10.657"}},
    )
    readings = [
        {"month": 10, "value": 900, "readingType": "02"},
        {"month": 11, "value": 1010, "readingType": "02"},
    ]
    aioclient_mock.get(
        f"{API}/meterreadings/v1/meter-reading/0021/history",
        json={"history": [{"year": 2026, "meters": [{"indexes": [{"readings": readings}]}]}]},
    )
    aioclient_mock.get(
        f"{API}/meterreadings/v1/meter-reading/0021/index",
        json={"readingPeriod": {"startDate": "2026-12-20", "endDate": "2026-12-28"}},
    )
    aioclient_mock.get(
        f"{API}/invoices/v1/invoices/list?accountContract=0021",
        json=[
            {"emissionDate": "05.12.2026", "issuedValue": 350.5},
            {"emissionDate": "05.11.2026", "issuedValue": 200},
        ],
    )


async def test_eon_sync(hass: HomeAssistant, aioclient_mock):
    mock_eon(aioclient_mock)
    entry, _ = await setup(hass, hub=EON)
    gas = entry.runtime_data.gas
    assert [r.value for r in gas.readings] == [900, 1010]
    assert gas.readings[0].when.day == 24
    assert (gas.price, gas.pcs) == (0.31, 10.657)
    invoice = hass.states.get("sensor.thermo_control_last_gas_invoice")
    assert float(invoice.state) == 350.5
    assert invoice.attributes["unit_of_measurement"] == "RON"

    diagnostics = str(await async_get_config_entry_diagnostics(hass, entry))
    for private in ("a@b.ro", "secret", "0021", "tok"):
        assert private not in diagnostics


async def test_eon_rejected_password_stops_retrying(hass: HomeAssistant, aioclient_mock):
    mock_eon(aioclient_mock, {"status": 400, "json": {"code": "6101"}})
    entry, _ = await setup(hass, hub=EON)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "eon_sign_in")
    calls = aioclient_mock.call_count
    await entry.runtime_data.gas.async_sync_eon()
    assert aioclient_mock.call_count == calls


async def test_eon_outage_keeps_estimating(hass: HomeAssistant, aioclient_mock, freezer):
    mock_eon(aioclient_mock, {"exc": TimeoutError()})
    await setup(hass, hub=EON)
    await run(hass, freezer, 1)
    assert value(hass, "gas_consumption") > 0
    assert ir.async_get(hass).async_get_issue(DOMAIN, "eon_sign_in") is None


async def test_eon_options_with_code(hass: HomeAssistant, aioclient_mock):
    mock_eon(
        aioclient_mock,
        {
            "status": 400,
            "json": {"code": "6054", "description": "sid", "secondFactorRecipient": "a***"},
        },
    )
    aioclient_mock.post(
        f"{API}/users/v1/second-factor-auth/login", json={"accessToken": "tok2", "expiresIn": 3600}
    )
    entry, _ = await setup(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    configure = hass.config_entries.options.async_configure
    flow = await configure(flow["flow_id"], {"next_step_id": "eon"})
    flow = await configure(flow["flow_id"], {"eon_email": "a@b.ro", "eon_password": "secret"})
    assert flow["step_id"] == "eon_code"
    flow = await configure(flow["flow_id"], {"code": "123456"})
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    gas = entry.runtime_data.gas
    assert entry.options["eon_contract"] == "0021"
    assert gas.eon["token"]["second_factor"] is True
    assert len(gas.readings) == 2


async def test_gas_options_clear_and_keep_other_sections(hass: HomeAssistant):
    entry, _ = await setup(hass, hub=GAS)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    configure = hass.config_entries.options.async_configure
    flow = await configure(flow["flow_id"], {"next_step_id": "gas"})
    flow = await configure(
        flow["flow_id"],
        {
            "gas_enabled": True,
            "uncontrolled_radiator_power": 800,
            "gas_reminder_days": 7,
            "gas_reminder_time": "20:00:00",
            "gas_pcs": 10.6,
        },
    )
    assert flow["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.gas.price is None
    assert entry.runtime_data.boiler_climate == "climate.boiler"
    assert hass.states.get("sensor.thermo_control_gas_cost_this_month").state == "unknown"
