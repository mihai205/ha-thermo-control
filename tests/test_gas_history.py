"""Import of past heating statistics."""

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .test_gas import GAS
from .test_integration import setup


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """The recorder must start before anything else uses hass."""


async def test_imports_old_statistics(hass: HomeAssistant):
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    start = dt_util.start_of_local_day() - timedelta(days=5)
    async_import_statistics(
        hass,
        {
            "has_sum": False,
            "mean_type": StatisticMeanType.ARITHMETIC,
            "name": None,
            "source": "recorder",
            "statistic_id": "sensor.old_heating",
            "unit_class": None,
            "unit_of_measurement": "%",
        },
        [
            {"start": dt_util.as_utc(start + timedelta(hours=h)), "mean": 50, "min": 0, "max": 100}
            for h in range(72)
        ],
    )
    await async_wait_recording_done(hass)
    entry, _ = await setup(hass, hub={**GAS, "gas_history_sensor": "sensor.old_heating"})
    await hass.async_block_till_done(wait_background_tasks=True)
    gas = entry.runtime_data.gas
    day = gas.days[start.date()]
    assert (day.boiler_h, day.rooms) == (12.0, None)
    assert len(gas.days) == 4
