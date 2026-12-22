"""Gas tracker: records boiler and room use, learns from meter readings, reminds and syncs."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EON_CONTRACT,
    CONF_EON_EMAIL,
    CONF_EON_PASSWORD,
    CONF_GAS_HISTORY_SENSOR,
    CONF_GAS_NOTIFY,
    CONF_GAS_PCS,
    CONF_GAS_PRICE,
    CONF_GAS_REMINDER_DAYS,
    CONF_GAS_REMINDER_TIME,
    CONF_RADIATOR_POWER,
    CONF_UNCONTROLLED_POWER,
    DATA_EON_TOKEN,
    DEFAULT_GAS_PCS,
    DEFAULT_GAS_REMINDER_DAYS,
    DEFAULT_GAS_REMINDER_TIME,
    DEFAULT_RADIATOR_POWER,
    DOMAIN,
)
from .eon import EonAuthError, EonClient, EonError, EonSecondFactorRequired
from .gas_model import (
    SOURCE_EON,
    SOURCE_MANUAL,
    DayUse,
    GasModel,
    Interval,
    Radiators,
    Reading,
    build_intervals,
    correction,
    features,
    fit,
    parse_eon_history,
    split_by_room,
    to_float,
    usage_between,
)

if TYPE_CHECKING:
    from .coordinator import ThermoCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 120
KEEP_DAYS = 3 * 366
HISTORY_DAYS = 730
MAX_M3_PER_DAY = 70.0  # a 25 kW boiler running flat out all day
CORRECT_WITHIN = timedelta(hours=12)
EON_SYNC_INTERVAL = timedelta(hours=24)
NOTIFY_ACTION = "THERMO_CONTROL_GAS_READING"
NOTIFY_TAG = "thermo_control_gas_reading"
ISSUE_EON = "eon_sign_in"

SRC_LIVE = "live"
SRC_HISTORY = "history"

TEXTS = {
    "en": {
        "title": "Gas meter reading",
        "ask": "Time to read the gas meter. My estimate is {estimate}. Reply with the number.",
        "ask_first": "Time to read the gas meter. Reply with the number shown.",
        "enter": "Enter reading",
        "send": "Save",
        "saved": "Saved: {value} m³.",
        "saved_error": "Saved: {value} m³. My estimate for this period was off by {error}%.",
        "bad": "That reading was not saved: {reason}",
        "nan": "it is not a number",
    },
    "ro": {
        "title": "Index contor gaz",
        "ask": "E timpul să citești contorul de gaz. Estimez {estimate}. Răspunde cu indexul.",
        "ask_first": "E timpul să citești contorul de gaz. Răspunde cu indexul afișat.",
        "enter": "Introdu indexul",
        "send": "Salvează",
        "saved": "Salvat: {value} m³.",
        "saved_error": "Salvat: {value} m³. Estimarea a greșit cu {error}%.",
        "bad": "Indexul nu a fost salvat: {reason}",
        "nan": "nu este un număr",
    },
}


def storage_key(entry_id: str) -> str:
    """Return the store name."""
    return f"{DOMAIN}.gas.{entry_id}"


def gas_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the store (private: it holds the E.ON session token)."""
    return Store(hass, STORAGE_VERSION, storage_key(entry_id), private=True)


@dataclass
class Snapshot:
    """Values shown by the sensors."""

    today: float = 0.0
    month: float = 0.0
    forecast: float | None = None
    hot_water_today: float = 0.0
    other_radiators_today: float = 0.0
    rooms_today: dict[str, float] = field(default_factory=dict)
    rooms_month: dict[str, float] = field(default_factory=dict)
    meter: float | None = None
    error: float | None = None


def _use_to_dict(use: DayUse) -> dict[str, Any]:
    rooms = None if use.rooms is None else {k: round(v, 4) for k, v in use.rooms.items()}
    return {"h": round(use.boiler_h, 4), "rooms": rooms}


def _use_from_dict(data: dict[str, Any]) -> DayUse:
    rooms = data.get("rooms")
    return DayUse(float(data["h"]), None if rooms is None else dict(rooms))


class GasTracker:
    """Estimate gas consumption."""

    def __init__(self, coordinator: ThermoCoordinator, conf: dict[str, Any]) -> None:
        """Create the tracker."""
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.entry = coordinator.entry
        self._conf = conf
        self._store = gas_store(self.hass, self.entry.entry_id)
        self.radiators = Radiators(
            {
                room_id: float(
                    self.entry.subentries[room_id].data.get(
                        CONF_RADIATOR_POWER, DEFAULT_RADIATOR_POWER
                    )
                )
                for room_id in coordinator.rooms
            },
            float(conf.get(CONF_UNCONTROLLED_POWER) or 0),
        )
        self.days: dict[date, DayUse] = {}
        self.day_sources: dict[date, str] = {}
        self.readings: list[Reading] = []
        self.total = 0.0
        self.eon: dict[str, Any] = {}
        self.model = GasModel()
        self.intervals: list[Interval] = []
        self.snapshot = Snapshot()
        self._history_done: str | None = None
        self._last: datetime | None = None
        self._burning = False
        self._rooms_on: list[str] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._syncing = False
        self._save_pending = False
        self._stopped = False

    # ----- settings -----
    @property
    def eon_enabled(self) -> bool:
        """E.ON account configured."""
        return bool(self._conf.get(CONF_EON_EMAIL) and self._conf.get(CONF_EON_CONTRACT))

    @property
    def pcs(self) -> float:
        """Calorific value in kWh/m³."""
        return self.eon.get("pcs") or float(self._conf.get(CONF_GAS_PCS) or DEFAULT_GAS_PCS)

    @property
    def price(self) -> float | None:
        """Price per kWh, VAT included."""
        return self.eon.get("price") or to_float(self._conf.get(CONF_GAS_PRICE)) or None

    @property
    def currency(self) -> str:
        """Currency of the price."""
        return "RON" if self.eon_enabled else self.hass.config.currency

    @property
    def burning(self) -> bool:
        """Boiler heating, as confirmed by its thermostat when that reports it."""
        entity_id = self.coordinator.boiler_climate
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            action = state.attributes.get("hvac_action")
            if action is not None:
                return str(action) == "heating"
        return self.coordinator.boiler_heating

    @property
    def last_reading(self) -> Reading | None:
        """Latest reading."""
        return max(self.readings, key=lambda r: r.when, default=None)

    # ----- lifecycle -----
    async def async_load(self) -> None:
        """Load stored data."""
        data = await self._store.async_load() or {}
        for key, item in data.get("days", {}).items():
            day = date.fromisoformat(key)
            self.days[day] = _use_from_dict(item)
            self.day_sources[day] = item.get("src", SRC_LIVE)
        for item in data.get("readings", []):
            partial = item.get("partial")
            self.readings.append(
                Reading(
                    dt_util.as_local(datetime.fromisoformat(item["when"])),
                    float(item["value"]),
                    item["source"],
                    None if partial is None else _use_from_dict(partial),
                    float(item.get("date_error", 0)),
                )
            )
        self.total = float(data.get("total", 0))
        self.eon = data.get("eon", {})
        self._history_done = data.get("history_done")
        contract = self._conf.get(CONF_EON_CONTRACT)
        token = self.hass.data.pop(DATA_EON_TOKEN, None)
        if not self.eon_enabled or self.eon.get("contract", contract) != contract:
            self.eon = {}
            self.readings = [r for r in self.readings if r.source != SOURCE_EON]
        if not self.eon_enabled:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_EON)
        elif token is not None:
            # Fresh sign-in from the options: sync right away.
            self.eon.update(token=token, blocked=False, last_sync=None)
        self._refit()

    @callback
    def async_start(self) -> None:
        """Start tracking. Must run before entities subscribe, so they see fresh values."""
        self._unsubs.append(self.coordinator.async_add_listener(self.tick))
        self._unsubs.append(async_at_started(self.hass, self._async_started))

    async def _async_started(self, _hass: HomeAssistant) -> None:
        if self._stopped:
            return
        now = dt_util.now()
        if now.date() not in self.days:
            # First day: take over what the on-time sensors have already counted.
            self.days[now.date()] = DayUse(
                self.coordinator.boiler_seconds_now() / 3600,
                {
                    room_id: room.heating_seconds_now() / 3600
                    for room_id, room in self.coordinator.rooms.items()
                },
            )
            self.day_sources[now.date()] = SRC_LIVE
        if self.coordinator.boiler_climate:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.coordinator.boiler_climate], self._handle_boiler
                )
            )
        self._unsubs.append(
            self.hass.bus.async_listen("mobile_app_notification_action", self._handle_reply)
        )
        if self._reminder_days > 0:
            at = dt_util.parse_time(
                str(self._conf.get(CONF_GAS_REMINDER_TIME) or DEFAULT_GAS_REMINDER_TIME)
            ) or dt_util.parse_time(DEFAULT_GAS_REMINDER_TIME)
            self._unsubs.append(
                async_track_time_change(
                    self.hass, self._handle_reminder, hour=at.hour, minute=at.minute, second=0
                )
            )
        self.tick()
        self.coordinator.async_notify()
        await self._import_history()
        if self.eon_enabled and not self._stopped:
            self._unsubs.append(
                async_track_time_interval(self.hass, self._handle_sync, EON_SYNC_INTERVAL)
            )
            last = self.eon.get("last_sync")
            if not last or dt_util.utcnow() - datetime.fromisoformat(last) > EON_SYNC_INTERVAL:
                await self.async_sync_eon()

    async def async_stop(self) -> None:
        """Stop and save."""
        self.tick()
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self._store.async_save(self._data())

    def _data(self) -> dict[str, Any]:
        self._save_pending = False
        oldest = dt_util.now().date() - timedelta(days=KEEP_DAYS)
        return {
            "days": {
                day.isoformat(): {**_use_to_dict(use), "src": self.day_sources.get(day, SRC_LIVE)}
                for day, use in sorted(self.days.items())
                if day >= oldest
            },
            "readings": [
                {
                    "when": r.when.isoformat(),
                    "value": r.value,
                    "source": r.source,
                    "partial": None if r.partial is None else _use_to_dict(r.partial),
                    "date_error": r.date_error_days,
                }
                for r in self.readings
            ],
            "total": round(self.total, 4),
            "eon": self.eon,
            "history_done": self._history_done,
        }

    def _save(self) -> None:
        # Asking again would push the pending write back, possibly forever.
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data, SAVE_DELAY)

    # ----- accounting -----
    @callback
    def _handle_boiler(self, _event: Event) -> None:
        if self.burning != self._burning:
            self.coordinator.async_notify()

    @callback
    def tick(self) -> None:
        """Account for the time since the last call and refresh the values."""
        if self._stopped:
            return
        now = dt_util.now()
        if self._last is not None:
            self._accrue(self._last, now)
        self._last = now
        self._burning = self.burning
        self._rooms_on = [room.subentry_id for room in self.coordinator.rooms_calling]
        self._refresh(now)
        self._save()

    def _accrue(self, start: datetime, end: datetime) -> None:
        while start < end:
            midnight = dt_util.start_of_local_day(start.date() + timedelta(days=1))
            stop = min(end, midnight)
            # Real elapsed time, also across daylight saving changes.
            hours = (dt_util.as_utc(stop) - dt_util.as_utc(start)).total_seconds() / 3600
            step = DayUse(0.0, {})
            if self._burning:
                step = DayUse(hours, dict.fromkeys(self._rooms_on, hours))
            use = self.days.setdefault(start.date(), DayUse())
            self.day_sources[start.date()] = SRC_LIVE
            use.boiler_h += step.boiler_h
            if use.rooms is None:
                use.rooms = {}
            for room_id, value in step.rooms.items():
                use.rooms[room_id] = use.rooms.get(room_id, 0.0) + value
            self.total += self.model.predict(features(step, hours / 24, self.radiators))
            start = stop

    # ----- model -----
    def _refit(self) -> None:
        now = dt_util.now()
        self.intervals = build_intervals(self.readings, self.days, self.radiators, now)
        self.model = fit(self.intervals)
        self._refresh(now)

    def _day_gas(self, day: date, days: float = 1.0) -> tuple[float, dict[str, float]]:
        use = self.days.get(day)
        if use is None:
            return 0.0, {}
        factor = correction(day, self.intervals, self.model)
        rooms, _other = split_by_room(use, self.model, self.radiators)
        amount = self.model.predict(features(use, days, self.radiators))
        return amount * factor, {k: v * factor for k, v in rooms.items()}

    def _refresh(self, now: datetime) -> None:
        today = now.date()
        start = dt_util.start_of_local_day(today)
        elapsed = (now - start).total_seconds() / 86400
        snap = Snapshot()
        use = self.days.get(today, DayUse())
        snap.today = self.model.predict(features(use, elapsed, self.radiators))
        snap.hot_water_today = self.model.hot_water(elapsed)
        snap.rooms_today, snap.other_radiators_today = split_by_room(
            use, self.model, self.radiators
        )
        snap.month = snap.today
        snap.rooms_month = dict(snap.rooms_today)
        for number in range(1, today.day):
            amount, rooms = self._day_gas(today.replace(day=number))
            snap.month += amount
            for room_id, value in rooms.items():
                snap.rooms_month[room_id] = snap.rooms_month.get(room_id, 0.0) + value

        recent = [today - timedelta(days=n) for n in range(1, 8)]
        known = [self._day_gas(day)[0] for day in recent if day in self.days]
        if known:
            next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
            remaining = (next_month - today).days - elapsed
            snap.forecast = snap.month + remaining * sum(known) / len(known)

        week_hours = [self.days[day] for day in recent if day in self.days]
        if week_hours:
            total = [0.0, 0.0, 0.0]
            for day_use in week_hours:
                x = features(day_use, 1.0, self.radiators)
                total = [a + b for a, b in zip(total, x, strict=True)]
            snap.error = self.model.expected_error((total[0], total[1], total[2]))

        snap.meter = self._estimate_meter(now)
        self.snapshot = snap

    def _estimate_meter(self, now: datetime) -> float | None:
        last = self.last_reading
        if last is None:
            return None
        current = Reading(now, 0.0, partial=self.days.get(now.date()))
        found = usage_between(last, current, self.days)
        if found is None:
            return None
        elapsed = (now - last.when).total_seconds() / 86400
        return last.value + self.model.predict(features(found[0], elapsed, self.radiators))

    # ----- readings -----
    def add_reading(self, value: float, when: datetime | None = None) -> float | None:
        """Add a manual reading. Returns the estimate's error for the period, in percent."""
        self.tick()
        now = dt_util.now()
        live = when is None
        when = now if when is None else dt_util.as_local(when)
        if when > now:
            raise ServiceValidationError("The reading is dated in the future")
        if value < 0:
            raise ServiceValidationError("The reading cannot be negative")
        # A new number shortly after another one corrects a typo.
        kept = [
            r
            for r in self.readings
            if r.source != SOURCE_MANUAL or abs(r.when - when) >= CORRECT_WITHIN
        ]
        manual = sorted((r for r in kept if r.source == SOURCE_MANUAL), key=lambda r: r.when)
        before = next((r for r in reversed(manual) if r.when < when), None)
        after = next((r for r in manual if r.when > when), None)
        for other in (before, after):
            if other is None:
                continue
            change = value - other.value if other is before else other.value - value
            days = abs((other.when - when).total_seconds()) / 86400
            if change < 0:
                raise ServiceValidationError(
                    f"{value} does not fit the reading of {other.value} from "
                    f"{other.when:%Y-%m-%d}: a meter only counts up"
                )
            if change > MAX_M3_PER_DAY * max(days, 1.0):
                raise ServiceValidationError(
                    f"{value} is too far from the reading of {other.value} from "
                    f"{other.when:%Y-%m-%d}: check the decimals"
                )
        partial = None
        if live:
            today = self.days.get(now.date(), DayUse())
            partial = DayUse(today.boiler_h, dict(today.rooms or {}))
        reading = Reading(when, value, SOURCE_MANUAL, partial)
        self.readings = [*kept, reading]
        self._after_change()
        used = [i for i in self.intervals if i.end is reading]
        if not used or used[-1] is not self.intervals[-1]:
            return None
        return self.model.errors[-1] * 100

    def delete_last_reading(self) -> None:
        """Remove the latest manual reading."""
        manual = [r for r in self.readings if r.source == SOURCE_MANUAL]
        if not manual:
            raise ServiceValidationError("There is no manual reading to delete")
        latest = max(manual, key=lambda r: r.when)
        self.readings = [r for r in self.readings if r is not latest]
        self._after_change()

    def _after_change(self) -> None:
        self._refit()
        self._save()
        self.coordinator.async_notify()

    # ----- history -----
    async def _import_history(self) -> None:
        """Fill in days before tracking started from long-term statistics."""
        sensor = self._conf.get(CONF_GAS_HISTORY_SENSOR) or ""
        if self._history_done == sensor or "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import statistics_during_period

        registry = er.async_get(self.hass)
        boiler = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry.entry_id}_boiler_on_time_today"
        )
        rooms = {
            room_id: registry.async_get_entity_id("sensor", DOMAIN, f"{room_id}_heating_time_today")
            for room_id in self.coordinator.rooms
        }
        ids = {i for i in (boiler, sensor, *rooms.values()) if i}
        today = dt_util.start_of_local_day()
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                today - timedelta(days=HISTORY_DAYS),
                today,
                ids,
                "day",
                None,
                {"change", "mean"},
            )
        except Exception:
            _LOGGER.exception("Could not read past heating statistics")
            return

        def rows(entity_id: str | None, key: str) -> Iterator[tuple[date, float]]:
            for row in stats.get(entity_id, []) if entity_id else []:
                if row.get(key) is not None:
                    yield (
                        dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date(),
                        row[key],
                    )

        found: dict[date, DayUse] = {}
        for day, percent in rows(sensor, "mean"):
            found[day] = DayUse(24 * percent / 100, None)
        for day, minutes in rows(boiler, "change"):
            found[day] = DayUse(max(0.0, minutes) / 60, {})
        for room_id, entity_id in rooms.items():
            for day, minutes in rows(entity_id, "change"):
                if day in found and found[day].rooms is not None:
                    found[day].rooms[room_id] = max(0.0, minutes) / 60
        self.days = {d: u for d, u in self.days.items() if self.day_sources[d] == SRC_LIVE}
        for day, use in found.items():
            if day not in self.days and day < today.date():
                self.days[day] = use
                self.day_sources[day] = SRC_HISTORY
        self._history_done = sensor
        _LOGGER.info("Imported %d past days of heating history", len(found))
        self._after_change()

    # ----- reminder -----
    @property
    def _reminder_days(self) -> int:
        value = self._conf.get(CONF_GAS_REMINDER_DAYS)
        return int(DEFAULT_GAS_REMINDER_DAYS if value is None else value)

    def _text(self, key: str, **values: Any) -> str:
        return TEXTS.get(self.hass.config.language, TEXTS["en"])[key].format(**values)

    @property
    def reading_due(self) -> bool:
        """A manual reading is due."""
        manual = [r.when for r in self.readings if r.source == SOURCE_MANUAL]
        if self._reminder_days <= 0:
            return False
        return not manual or (dt_util.now().date() - max(manual).date()).days >= self._reminder_days

    async def _handle_reminder(self, _now: datetime) -> None:
        if not self.reading_due:
            return
        meter = self.snapshot.meter
        message = (
            self._text("ask_first")
            if meter is None
            else self._text("ask", estimate=f"{meter:.1f} m³")
        )
        await self._notify(message, ask=True)

    async def _notify(self, message: str, ask: bool = False) -> None:
        data: dict[str, Any] = {"tag": NOTIFY_TAG}
        if ask:
            data["actions"] = [
                {
                    "action": NOTIFY_ACTION,
                    "title": self._text("enter"),
                    "behavior": "textInput",
                    "textInputButtonTitle": self._text("send"),
                    "textInputPlaceholder": "1234.5",
                }
            ]
        for service in self._conf.get(CONF_GAS_NOTIFY) or []:
            name = str(service).removeprefix("notify.")
            if not self.hass.services.has_service("notify", name):
                _LOGGER.warning("Notification target notify.%s does not exist", name)
                continue
            try:
                await self.hass.services.async_call(
                    "notify",
                    name,
                    {"title": self._text("title"), "message": message, "data": data},
                    blocking=True,
                )
            except Exception:
                _LOGGER.exception("Could not notify notify.%s", name)

    async def _handle_reply(self, event: Event) -> None:
        if event.data.get("action") != NOTIFY_ACTION:
            return
        value = to_float(event.data.get("reply_text"))
        if value is None:
            await self._notify(self._text("bad", reason=self._text("nan")), ask=True)
            return
        try:
            error = self.add_reading(value)
        except ServiceValidationError as err:
            await self._notify(self._text("bad", reason=str(err)), ask=True)
            return
        if error is None:
            await self._notify(self._text("saved", value=f"{value:g}"))
        else:
            await self._notify(
                self._text("saved_error", value=f"{value:g}", error=f"{abs(error):.0f}")
            )

    # ----- E.ON -----
    async def _handle_sync(self, _now: datetime) -> None:
        await self.async_sync_eon()

    async def async_sync_eon(self) -> None:
        """Fetch readings, price and invoices."""
        if self._syncing or self._stopped or self.eon.get("blocked"):
            return
        self._syncing = True
        contract = self._conf[CONF_EON_CONTRACT]
        client = EonClient(
            async_get_clientsession(self.hass),
            self._conf[CONF_EON_EMAIL],
            self._conf.get(CONF_EON_PASSWORD, ""),
            self.eon.get("token"),
        )
        try:
            history = await client.meter_history(contract)
            period = await client.reading_period(contract)
            details = await client.contract(contract)
            invoices = await client.invoices(contract)
        except (EonAuthError, EonSecondFactorRequired) as err:
            # Stop here: retrying could lock the account or send codes every day.
            _LOGGER.warning("E.ON sync paused: %s", err)
            self.eon["blocked"] = True
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_EON,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_EON,
            )
            self._save()
            return
        except EonError as err:
            _LOGGER.warning("E.ON sync failed, will retry tomorrow: %s", err)
            return
        finally:
            self._syncing = False
            if not self._stopped:
                self.eon["token"] = client.token
        if self._stopped:
            return
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_EON)
        self._apply_eon(contract, history, period, details, invoices)

    def _apply_eon(
        self, contract: str, history: Any, period: Any, details: Any, invoices: Any
    ) -> None:
        now = dt_util.now()
        day, date_error = _reading_window(period)
        readings = parse_eon_history(history, day, now.tzinfo, now, date_error)
        if readings:
            self.readings = [r for r in self.readings if r.source != SOURCE_EON] + readings
        else:
            _LOGGER.warning("E.ON returned no usable gas readings")

        prices = details.get("supplierAndDistributionPrice") if isinstance(details, dict) else None
        if isinstance(prices, dict):
            price = to_float(prices.get("contractualPriceWithVat"))
            if price and price > 20:  # given per MWh
                price /= 1000
            if price and 0.01 < price < 5:
                self.eon["price"] = price
            pcs = to_float(prices.get("pcs"))
            if pcs and 8 < pcs < 13:
                self.eon["pcs"] = pcs

        issued = []
        for item in invoices if isinstance(invoices, list) else []:
            if not isinstance(item, dict) or item.get("storno"):
                continue
            amount = to_float(item.get("issuedValue"))
            try:
                when = datetime.strptime(str(item.get("emissionDate")), "%d.%m.%Y").date()
            except ValueError:
                continue
            if amount is not None:
                issued.append({"date": when.isoformat(), "amount": amount})
        self.eon["invoices"] = sorted(issued, key=lambda i: i["date"])
        self.eon["contract"] = contract
        self.eon["last_sync"] = dt_util.utcnow().isoformat()
        self._after_change()


def _reading_window(period: Any) -> tuple[int, float]:
    """Return the usual reading day and its uncertainty from E.ON's reading period."""
    window = period.get("readingPeriod") if isinstance(period, dict) else None
    if isinstance(window, dict):
        try:
            start = date.fromisoformat(str(window.get("startDate"))[:10])
            end = date.fromisoformat(str(window.get("endDate"))[:10])
        except ValueError:
            pass
        else:
            if 0 <= (end - start).days <= 31:
                middle = start + (end - start) / 2
                return middle.day, max(1.0, (end - start).days / 3)
    return 25, 4.0


__all__ = ["GasTracker", "Snapshot", "gas_store"]
