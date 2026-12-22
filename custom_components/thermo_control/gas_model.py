"""Pure gas consumption model (no Home Assistant imports).

Gas used over a period is modelled as::

    gas = base * days + boiler_hours * (rate + slope * (load - LOAD_REF))

``base`` is hot water (m³/day), ``rate`` the burn rate with a typical share of the
radiators open (m³/h) and ``slope`` how much the rate grows as more radiators open.
The three parameters start from a physical guess and are refined by every meter
reading (recursive Bayesian linear regression), so uncertainty shrinks over time.
"""

from __future__ import annotations

import calendar
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

LOAD_REF = 0.6
# A satisfied room's valve is set just above target, so it still takes some heat.
SATISFIED_OPEN = 0.3

PRIOR_MEAN = (0.7, 0.7, 0.6)
PRIOR_SD = (0.4, 0.4, 0.4)
MIN_BASE = 0.0
MIN_RATE = 0.05
MAX_RATE = 2.2  # about 20.8 kW of heat input, the most a 24 kW class boiler uses for heating

MODEL_ERROR = 0.08  # day-to-day variation the model cannot explain
ROUGH_HISTORY_ERROR = 0.2  # extra, for days known only from a heating-percentage sensor
READING_ERROR_M3 = 0.1
AGE_ERROR_PER_YEAR = 0.5  # old readings count less, so the model can follow changes
MAX_MISSING_DAYS = 0.1
MIN_INTERVAL_DAYS = 1.0
MIN_INTERVAL_DAYS_UNDATED = 10.0

SOURCE_MANUAL = "manual"
SOURCE_EON = "eon"

type Vector = tuple[float, float, float]


@dataclass
class DayUse:
    """Boiler and room heating hours. ``rooms`` is None when only the boiler is known."""

    boiler_h: float = 0.0
    rooms: dict[str, float] | None = field(default_factory=dict)

    def minus(self, other: DayUse) -> DayUse:
        """Return the use in this record but not in ``other``."""
        rooms = None
        if self.rooms is not None and other.rooms is not None:
            rooms = {k: max(0.0, v - other.rooms.get(k, 0.0)) for k, v in self.rooms.items()}
        return DayUse(max(0.0, self.boiler_h - other.boiler_h), rooms)

    def scaled(self, factor: float) -> DayUse:
        """Return a fraction of this record."""
        rooms = None if self.rooms is None else {k: v * factor for k, v in self.rooms.items()}
        return DayUse(self.boiler_h * factor, rooms)


@dataclass
class Reading:
    """A meter reading. ``partial`` is that day's use up to the reading, when known."""

    when: datetime  # timezone aware, local
    value: float
    source: str = SOURCE_MANUAL
    partial: DayUse | None = None
    date_error_days: float = 0.0


@dataclass
class Radiators:
    """Radiator sizes in watts."""

    rooms: Mapping[str, float]
    uncontrolled: float = 0.0

    def open_shares(self, use: DayUse) -> dict[str | None, float]:
        """Return each room's open radiator power; key None is the uncontrolled ones."""
        shares: dict[str | None, float] = {None: self.uncontrolled}
        for room_id, power in self.rooms.items():
            hours = (use.rooms or {}).get(room_id, 0.0)
            ratio = min(1.0, hours / use.boiler_h) if use.boiler_h > 0 else 0.0
            shares[room_id] = power * (ratio + SATISFIED_OPEN * (1 - ratio))
        return shares

    def load(self, use: DayUse) -> float:
        """Return the share of all radiators that was open while the boiler ran (0..1)."""
        total = self.uncontrolled + sum(self.rooms.values())
        if use.boiler_h <= 0 or use.rooms is None or total <= 0:
            return LOAD_REF
        return sum(self.open_shares(use).values()) / total


def features(use: DayUse, days: float, radiators: Radiators) -> Vector:
    """Return the regression inputs."""
    return (days, use.boiler_h, use.boiler_h * (radiators.load(use) - LOAD_REF))


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@dataclass
class Interval:
    """Metered gas between two readings."""

    start: Reading
    end: Reading
    m3: float
    x: Vector
    sigma: float

    @property
    def days(self) -> float:
        """Length in days."""
        return self.x[0]


class GasModel:
    """Parameters with uncertainty."""

    def __init__(self) -> None:
        """Start from the physical guess."""
        self.theta: list[float] = list(PRIOR_MEAN)
        self.cov: list[list[float]] = [
            [PRIOR_SD[i] ** 2 if i == j else 0.0 for j in range(3)] for i in range(3)
        ]
        self.intervals_used = 0
        self.errors: list[float] = []

    def predict(self, x: Vector) -> float:
        """Return gas in m³, kept within what is physically possible."""
        days, hours, weighted = x
        base = max(MIN_BASE, self.theta[0])
        if hours <= 0:
            return base * days
        rate = self.theta[1] + self.theta[2] * weighted / hours
        return base * days + hours * min(MAX_RATE, max(MIN_RATE, rate))

    def hot_water(self, days: float) -> float:
        """Return the hot water part in m³."""
        return max(MIN_BASE, self.theta[0]) * days

    def learn(self, interval: Interval) -> None:
        """Refine the parameters with one metered interval."""
        x = interval.x
        # Judge the model on data it has not seen yet: an honest accuracy figure.
        self.errors.append((self.predict(x) - interval.m3) / interval.m3)
        px = [_dot(row, x) for row in self.cov]
        gain_div = _dot(x, px) + interval.sigma**2
        residual = interval.m3 - _dot(x, self.theta)
        self.theta = [t + p * residual / gain_div for t, p in zip(self.theta, px, strict=True)]
        self.cov = [[self.cov[i][j] - px[i] * px[j] / gain_div for j in range(3)] for i in range(3)]
        self.intervals_used += 1

    def expected_error(self, x: Vector) -> float | None:
        """Return the expected relative error (one standard deviation) for a period."""
        amount = self.predict(x)
        if amount <= 0:
            return None
        variance = max(0.0, _dot(x, [_dot(row, x) for row in self.cov]))
        return math.sqrt(variance + (MODEL_ERROR * amount) ** 2) / amount


def usage_between(
    start: Reading, end: Reading, days: Mapping[date, DayUse]
) -> tuple[DayUse, bool] | None:
    """Sum the use between two readings.

    Returns ``(use, rough)``; ``rough`` means some days lack room detail. None when too
    many days are unknown.
    """
    first, last = start.when.date(), end.when.date()
    total_days = (last - first).days + 1
    boiler_h = 0.0
    rooms: dict[str, float] = {}
    missing = 0
    rough = False
    for offset in range(total_days):
        day = first + timedelta(days=offset)
        use = days.get(day)
        if day == last and end.partial is not None:
            use = end.partial
        elif use is not None and day == last:
            use = use.scaled(_day_fraction(end.when))
        if use is None:
            missing += 1
            continue
        if day == first:
            before = start.partial
            if before is None:
                full = days.get(day, use)
                before = full.scaled(_day_fraction(start.when))
            use = use.minus(before)
        boiler_h += use.boiler_h
        if use.rooms is None:
            if use.boiler_h > 0:
                rough = True
        else:
            for room_id, hours in use.rooms.items():
                rooms[room_id] = rooms.get(room_id, 0.0) + hours
    if missing > total_days * MAX_MISSING_DAYS:
        return None
    use = DayUse(boiler_h, None if rough else rooms)
    if missing:
        use = use.scaled(total_days / (total_days - missing))
    return use, rough


def _day_fraction(when: datetime) -> float:
    return (when.hour * 3600 + when.minute * 60 + when.second) / 86400


def clean_readings(readings: Iterable[Reading]) -> list[Reading]:
    """Sort readings and drop provider readings next to an exactly dated manual one."""
    ordered = sorted(readings, key=lambda r: r.when)
    manual = [r.when for r in ordered if r.source == SOURCE_MANUAL]
    return [
        r
        for r in ordered
        if r.source == SOURCE_MANUAL
        or all(abs((r.when - m).total_seconds()) > 10 * 86400 for m in manual)
    ]


def build_intervals(
    readings: Iterable[Reading],
    days: Mapping[date, DayUse],
    radiators: Radiators,
    now: datetime,
) -> list[Interval]:
    """Turn consecutive readings into learnable intervals."""
    intervals: list[Interval] = []
    ordered = clean_readings(readings)
    if not ordered:
        return intervals
    start = ordered[0]
    for end in ordered[1:]:
        m3 = end.value - start.value
        length = (end.when - start.when).total_seconds() / 86400
        dated = not (start.date_error_days or end.date_error_days)
        if m3 < 0:  # the meter was replaced
            start = end
            continue
        if length < (MIN_INTERVAL_DAYS if dated else MIN_INTERVAL_DAYS_UNDATED) or m3 == 0:
            continue  # too short to learn from: extend to the next reading
        found = usage_between(start, end, days)
        if found is not None:
            use, rough = found
            relative = math.hypot(MODEL_ERROR, ROUGH_HISTORY_ERROR if rough else 0.0)
            dates = math.hypot(start.date_error_days, end.date_error_days)
            sigma = math.hypot(READING_ERROR_M3, relative * m3, dates * m3 / length)
            age_years = max(0.0, (now - end.when).total_seconds() / (365 * 86400))
            sigma *= 1 + AGE_ERROR_PER_YEAR * age_years
            x = features(use, length, radiators)
            intervals.append(Interval(start, end, m3, x, sigma))
        start = end
    return intervals


def fit(intervals: Iterable[Interval]) -> GasModel:
    """Fit a model to all intervals, oldest first."""
    model = GasModel()
    for interval in intervals:
        model.learn(interval)
    return model


def correction(day: date, intervals: Iterable[Interval], model: GasModel) -> float:
    """Return metered / modelled gas for a past day, or 1 when no readings span it."""
    noon = time(12)
    for interval in intervals:
        when = datetime.combine(day, noon, interval.start.when.tzinfo)
        if interval.start.when <= when < interval.end.when:
            predicted = model.predict(interval.x)
            if predicted <= 0:
                return 1.0
            return min(3.0, max(0.3, interval.m3 / predicted))
    return 1.0


def split_by_room(
    use: DayUse, model: GasModel, radiators: Radiators
) -> tuple[dict[str, float], float]:
    """Split heating gas (m³) into rooms and uncontrolled radiators."""
    heating = model.predict(features(use, 0.0, radiators))
    shares = radiators.open_shares(use)
    total = sum(shares.values())
    if total <= 0 or use.rooms is None:
        return {}, heating
    parts = {k: heating * v / total for k, v in shares.items() if k is not None}
    return parts, heating * shares[None] / total


def parse_eon_history(
    data: object, reading_day: int, tz, now: datetime, date_error_days: float
) -> list[Reading]:
    """Extract real (not estimated) readings from E.ON's meter history.

    E.ON gives only year and month, so the day is assumed to be ``reading_day``.
    """
    readings: list[Reading] = []
    history = data.get("history") if isinstance(data, dict) else None
    for year_item in history if isinstance(history, list) else []:
        if not isinstance(year_item, dict):
            continue
        for meter in year_item.get("meters") or []:
            indexes = meter.get("indexes") if isinstance(meter, dict) else None
            if not indexes or not isinstance(indexes[0], dict):
                continue
            for item in indexes[0].get("readings") or []:
                if not isinstance(item, dict) or str(item.get("readingType")) not in ("01", "02"):
                    continue
                value = to_float(item.get("value"))
                try:
                    year, month = int(year_item["year"]), int(item["month"])
                    day = min(reading_day, calendar.monthrange(year, month)[1])
                    when = datetime(year, month, day, 12, tzinfo=tz)
                except (KeyError, TypeError, ValueError, calendar.IllegalMonthError):
                    continue
                if value is not None:
                    readings.append(
                        Reading(min(when, now), value, SOURCE_EON, None, date_error_days)
                    )
    return sorted(readings, key=lambda r: r.when)


def to_float(value: object) -> float | None:
    """Parse a number, accepting a decimal comma."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).strip().replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) else None
