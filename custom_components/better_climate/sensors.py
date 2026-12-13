"""Room sensor selection, units, report freshness and optional spike rejection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

CELSIUS = UnitOfTemperature.CELSIUS


@dataclass(frozen=True, slots=True)
class Reading:
    """A sample or the reason it must not drive the controller."""

    entity_id: str
    value: float | None
    reason: str
    reported: datetime | None


def sensor_value(state: State | None, unit: str) -> float | None:
    """Return a room reading in HA units. Keep unitless legacy sensors usable."""
    if state is None:
        return None
    source = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or unit
    if source not in (CELSIUS, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN):
        return None
    try:
        value = float(state.state)
    except (ValueError, TypeError, OverflowError):
        return None
    if not isfinite(value):
        return None
    celsius = TemperatureConverter.convert(value, source, CELSIUS)
    if not -40 <= celsius <= 85:
        return None
    return round(TemperatureConverter.convert(value, source, unit), 4)


class RoomSensors:
    """Prefer the primary reading and recover automatically after a valid report."""

    def __init__(
        self,
        hass: HomeAssistant,
        primary: str,
        backup: str | None,
        timeout_minutes: float,
        jump_limit: float,
    ) -> None:
        self.hass = hass
        self.ids = (primary, backup) if backup else (primary,)
        self.timeout = timedelta(minutes=timeout_minutes)
        self.jump = jump_limit
        self._accepted: dict[str, float] = {}
        self._suspect: dict[str, float] = {}
        self.last_valid: datetime | None = None

    def observe(self, entity_id: str) -> None:
        """Only reports, never repeated property reads, can confirm a jump."""
        state = self.hass.states.get(entity_id)
        value = sensor_value(state, self.hass.config.units.temperature_unit)
        if state is None or value is None:
            self._suspect.pop(entity_id, None)
            return
        previous = self._accepted.get(entity_id)
        suspect = self._suspect.get(entity_id)
        if (
            self.jump
            and previous is not None
            and abs(value - previous) > self.jump
            and (suspect is None or abs(value - suspect) > self.jump / 2)
        ):
            self._suspect[entity_id] = value
            return
        self._suspect.pop(entity_id, None)
        self._accepted[entity_id] = value
        if self.last_valid is None or state.last_reported > self.last_valid:
            self.last_valid = state.last_reported

    def readings(self) -> tuple[Reading, ...]:
        """Return an ordered snapshot. Identical, freshly reported values count."""
        now = dt_util.utcnow()
        out = []
        for entity_id in self.ids:
            state = self.hass.states.get(entity_id)
            value = sensor_value(state, self.hass.config.units.temperature_unit)
            reported = state.last_reported if state is not None else None
            if value is None:
                reason = "invalid"
            elif self.timeout and reported and now - reported >= self.timeout:
                value, reason = None, "stale"
            elif entity_id in self._suspect:
                value, reason = None, "unconfirmed"
            else:
                reason = "ok"
            out.append(Reading(entity_id, value, reason, reported))
        return tuple(out)

    def selected(self) -> Reading:
        """Return the selected sample, or the primary failure if none is usable."""
        readings = self.readings()
        return next((r for r in readings if r.value is not None), readings[0])

    def next_check(self) -> float | None:
        """Time until the first valid sample expires, even without more events."""
        if not self.timeout:
            return None
        now = dt_util.utcnow()
        delays = [
            (r.reported + self.timeout - now).total_seconds()
            for r in self.readings()
            if r.value is not None and r.reported
        ]
        return max(0.05, min(delays)) if delays else None
