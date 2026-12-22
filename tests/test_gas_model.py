"""Gas model tests on a simulated winter."""

import random
from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.thermo_control.gas_model import (
    SOURCE_EON,
    DayUse,
    GasModel,
    Radiators,
    Reading,
    build_intervals,
    clean_readings,
    correction,
    features,
    fit,
    parse_eon_history,
    split_by_room,
    to_float,
)

RADIATORS = Radiators({"living": 2500, "bedroom": 1200, "ema": 1200}, 1200)
START = date(2026, 1, 1)
TRUE = (0.9, 0.55, 0.8)


def winter(days=120, seed=1):
    rng = random.Random(seed)
    uses, gas = {}, {}
    for n in range(days):
        hours = max(0.0, rng.gauss(12 - n * 0.09, 2.5))
        rooms = {k: hours * rng.uniform(0.1, 1.0) for k in RADIATORS.rooms}
        use = DayUse(hours, rooms)
        x = features(use, 1, RADIATORS)
        amount = TRUE[0] * x[0] + TRUE[1] * x[1] + TRUE[2] * x[2]
        uses[START + timedelta(days=n)] = use
        gas[START + timedelta(days=n)] = max(0.0, amount * rng.gauss(1, 0.08))
    return uses, gas


def at(n, hour=0):
    return datetime(START.year, START.month, START.day, hour, tzinfo=UTC) + timedelta(days=n)


def read_every(gas, step, days=120):
    return [
        Reading(at(n), 1000 + sum(v for d, v in gas.items() if d < START + timedelta(days=n)))
        for n in range(0, days + 1, step)
    ]


@pytest.mark.parametrize("seed", range(8))
def test_weekly_readings_make_it_accurate(seed):
    uses, gas = winter(seed=seed)
    intervals = build_intervals(read_every(gas, 7), uses, RADIATORS, at(120))
    model = fit(intervals)
    assert model.intervals_used == 17
    late = [abs(e) for e in model.errors[-8:]]
    assert sum(late) / len(late) < 0.08
    # A month nobody metered separately
    x = [features(uses[START + timedelta(days=n)], 1, RADIATORS) for n in range(30, 60)]
    month = tuple(sum(v[i] for v in x) for i in range(3))
    actual = sum(gas[START + timedelta(days=n)] for n in range(30, 60))
    assert model.predict(month) == pytest.approx(actual, rel=0.06)


def test_expected_error_shrinks():
    uses, gas = winter()
    x = (7.0, 80.0, 0.0)
    intervals = build_intervals(read_every(gas, 7), uses, RADIATORS, at(120))
    errors = [fit(intervals[:n]).expected_error(x) for n in (0, 2, 17)]
    assert errors[0] > errors[1] > errors[2]
    assert errors[2] < 0.12


def test_partial_days_line_up_with_reading_time():
    noon = DayUse(4.0, {"living": 2.0})
    days = {
        START: DayUse(10.0, {"living": 6.0}),
        START + timedelta(days=1): DayUse(8.0, {"living": 8.0}),
        START + timedelta(days=2): DayUse(9.0, {"living": 9.0}),
    }
    readings = [
        Reading(at(0, 12), 100.0, partial=noon),
        Reading(at(2, 12), 110.0, partial=DayUse(3.0, {"living": 1.0})),
    ]
    (interval,) = build_intervals(readings, days, RADIATORS, at(3))
    assert interval.x[0] == 2.0
    assert interval.x[1] == pytest.approx(6 + 8 + 3)


def test_unknown_days_and_meter_swap_are_not_learned():
    uses, gas = winter()
    readings = read_every(gas, 30)
    for n in range(35, 50):
        del uses[START + timedelta(days=n)]
    assert len(build_intervals(readings, uses, RADIATORS, at(120))) == 3
    readings[3].value = 5.0  # new meter
    readings[4].value = 90.0
    assert len(build_intervals(readings, uses, RADIATORS, at(120))) == 2


def test_past_days_match_the_meter():
    uses, gas = winter()
    readings = read_every(gas, 30)
    intervals = build_intervals(readings, uses, RADIATORS, at(120))
    model = GasModel()  # deliberately untrained
    total = 0.0
    for n in range(30):
        day = START + timedelta(days=n)
        amount = model.predict(features(uses[day], 1, RADIATORS))
        total += amount * correction(day, intervals, model)
    assert total == pytest.approx(readings[1].value - readings[0].value, rel=0.02)


def test_rooms_and_towel_radiators_add_up():
    use = DayUse(10.0, {"living": 10.0, "bedroom": 0.0, "ema": 5.0})
    model = GasModel()
    rooms, other = split_by_room(use, model, RADIATORS)
    assert sum(rooms.values()) + other == pytest.approx(model.predict(features(use, 0, RADIATORS)))
    assert rooms["living"] > rooms["ema"] > rooms["bedroom"] > 0
    assert other > 0


def test_burn_rate_stays_physical():
    model = GasModel()
    model.theta = [-1.0, 9.0, 0.0]
    assert model.predict((1.0, 10.0, 0.0)) == pytest.approx(22.0)
    assert model.predict((1.0, 0.0, 0.0)) == 0.0


def test_eon_history_skips_estimates():
    data = {
        "history": [
            {
                "year": 2025,
                "meters": [
                    {
                        "indexes": [
                            {
                                "readings": [
                                    {"month": 1, "value": 100, "readingType": "02"},
                                    {"month": 2, "value": "180,5", "readingType": "01"},
                                    {"month": 3, "value": 250, "readingType": "03"},
                                    {"month": 13, "value": 1, "readingType": "01"},
                                    None,
                                ]
                            }
                        ]
                    }
                ],
            },
            "junk",
        ]
    }
    found = parse_eon_history(data, 31, UTC, at(0), 3)
    assert [(r.when.date(), r.value) for r in found] == [
        (date(2025, 1, 31), 100),
        (date(2025, 2, 28), 180.5),
    ]
    assert parse_eon_history(None, 25, UTC, at(0), 3) == []


def test_own_reading_replaces_nearby_provider_reading():
    readings = [
        Reading(at(0), 1.0, SOURCE_EON, None, 3),
        Reading(at(29), 9.0, SOURCE_EON, None, 3),
        Reading(at(31), 10.0),
    ]
    assert [r.value for r in clean_readings(readings)] == [1.0, 10.0]


def test_to_float():
    assert to_float(" 1234,5 ") == 1234.5
    assert to_float("abc") is None
    assert to_float("nan") is None
    assert to_float(None) is None
