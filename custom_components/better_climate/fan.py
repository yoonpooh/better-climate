"""Optional fan ownership, direction, speed, and bounded retry handling."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from math import ceil, isfinite
from typing import Any

from homeassistant.components.climate.const import HVACMode
from homeassistant.components.fan import (
    ATTR_DIRECTION,
    ATTR_PERCENTAGE,
    ATTR_PERCENTAGE_STEP,
    DIRECTION_FORWARD,
    DIRECTION_REVERSE,
    SERVICE_SET_DIRECTION,
    SERVICE_SET_PERCENTAGE,
    FanEntityFeature,
)
from homeassistant.components.fan import (
    DOMAIN as FAN_DOMAIN,
)
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.util.unit_conversion import TemperatureDeltaConverter

from .sensors import CELSIUS

_LOGGER = logging.getLogger(__name__)
FAN_SPEED_STEP = 0.5
FAN_SPEED_HYSTERESIS = 0.1


def _available(state: State | None) -> bool:
    return state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)


class FanController:
    """Own only a fan we started or deliberately adopted in this session."""

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str | None,
        interval: float,
        *,
        active_mode: Callable[[], HVACMode | None],
        room: Callable[[], float | None],
        target: Callable[[HVACMode], float | None],
        spawn: Callable[[Coroutine[Any, Any, None]], None],
    ) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self._interval = interval
        self._active_mode = active_mode
        self._room = room
        self._control_target = target
        self._spawn = spawn
        self._lock = asyncio.Lock()
        self.owned = False
        self.manual_off_mode: HVACMode | None = None
        self.target: tuple[HVACMode, int | None] | None = None
        self.retry_used = False
        self.retry_timer: Callable[[], None] | None = None

    @callback
    def observe(self, event: Event[EventStateChangedData]) -> None:
        """Honor a manual stop and refresh after a fan reconnects."""
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        mode = self._active_mode()
        if (
            old_state is not None
            and old_state.state == STATE_ON
            and new_state is not None
            and new_state.state == STATE_OFF
            and mode in (HVACMode.COOL, HVACMode.HEAT)
        ):
            self.manual_off_mode = mode
            self.owned = False
            self.cancel_retry()
            return
        if new_state is not None and new_state.state == STATE_ON:
            self.manual_off_mode = None
        if not _available(old_state) and _available(new_state):
            self.cancel_retry()
            self.retry_used = False
            self._spawn(self.sync())
        return

    async def sync(
        self, mode: HVACMode | None = None, *, retry: bool = False, adopt: bool = False
    ) -> None:
        """Serialize fan operations independently of climate service callbacks."""
        if self.entity_id is None:
            return
        async with self._lock:
            await self._sync_locked(mode, retry=retry, adopt=adopt)

    async def _sync_locked(
        self,
        mode: HVACMode | None = None,
        *,
        retry: bool = False,
        adopt: bool = False,
    ) -> None:
        """Match the optional ceiling fan to the active HVAC mode."""
        if self.entity_id is None:
            return
        if mode is None:
            mode = self._active_mode()
        if mode is None:
            return
        if mode == HVACMode.OFF:
            self.manual_off_mode = None
        elif self.manual_off_mode == mode:
            self.cancel_retry()
            return
        else:
            self.manual_off_mode = None

        fan = self.hass.states.get(self.entity_id)
        percentage = self._percentage(mode, fan)
        target = (mode, percentage)
        if retry:
            self.cancel_retry()
            if target != self.target or self._active_mode() != mode:
                return
            self.retry_used = True
        elif target != self.target:
            self.cancel_retry()
            self.target = target
            self.retry_used = False

        if mode == HVACMode.OFF and not self.owned:
            self.cancel_retry()
            return

        if fan is None or not _available(fan):
            if not retry:
                self._set_retry(mode)
            return
        if adopt and mode in (HVACMode.COOL, HVACMode.HEAT) and fan.state == STATE_ON:
            self.owned = True

        direction = (
            DIRECTION_FORWARD
            if mode == HVACMode.COOL
            else DIRECTION_REVERSE
            if mode == HVACMode.HEAT
            else None
        )
        if not (
            FanEntityFeature(fan.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
            & FanEntityFeature.DIRECTION
        ):
            direction = None
        percentage_matches = percentage is None or self._percentage_matches(
            fan, percentage
        )
        matches = (
            fan.state == STATE_OFF
            if mode == HVACMode.OFF
            else fan.state == STATE_ON
            and (direction is None or fan.attributes.get(ATTR_DIRECTION) == direction)
            and percentage_matches
        )
        if matches:
            if mode == HVACMode.OFF:
                self.owned = False
            self.cancel_retry()
            return
        if not retry and (self.retry_used or self.retry_timer is not None):
            return

        try:
            if mode == HVACMode.OFF:
                if fan.state != STATE_OFF:
                    await self.hass.services.async_call(
                        FAN_DOMAIN,
                        SERVICE_TURN_OFF,
                        {"entity_id": self.entity_id},
                        blocking=True,
                    )
                self.owned = False
                return
            if mode not in (HVACMode.COOL, HVACMode.HEAT):
                return

            if (
                direction is not None
                and fan.attributes.get(ATTR_DIRECTION) != direction
            ):
                await self.hass.services.async_call(
                    FAN_DOMAIN,
                    SERVICE_SET_DIRECTION,
                    {
                        "entity_id": self.entity_id,
                        ATTR_DIRECTION: direction,
                    },
                    blocking=True,
                )
            if fan.state != STATE_ON:
                data: dict[str, Any] = {"entity_id": self.entity_id}
                if percentage is not None:
                    data[ATTR_PERCENTAGE] = percentage
                await self.hass.services.async_call(
                    FAN_DOMAIN,
                    SERVICE_TURN_ON,
                    data,
                    blocking=True,
                )
                self.owned = True
            elif not percentage_matches:
                await self.hass.services.async_call(
                    FAN_DOMAIN,
                    SERVICE_SET_PERCENTAGE,
                    {
                        "entity_id": self.entity_id,
                        ATTR_PERCENTAGE: percentage,
                    },
                    blocking=True,
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to synchronize ceiling fan %s: %s",
                self.entity_id,
                err,
            )
        if not retry:
            self._set_retry(mode)

    def _percentage(self, mode: HVACMode, fan: State | None) -> int | None:
        """Return the fan speed for the current room temperature difference."""
        room_temperature = self._room()
        target_temperature = self._control_target(mode)
        if (
            fan is None
            or mode not in (HVACMode.COOL, HVACMode.HEAT)
            or room_temperature is None
            or target_temperature is None
            or not (
                FanEntityFeature(fan.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
                & FanEntityFeature.SET_SPEED
            )
        ):
            return None
        try:
            percentage_step = float(fan.attributes[ATTR_PERCENTAGE_STEP])
        except (KeyError, TypeError, ValueError):
            return None
        if not isfinite(percentage_step) or not 0 < percentage_step <= 100:
            return None

        delta = room_temperature - target_temperature
        if mode == HVACMode.HEAT:
            delta = -delta
        difference = round(
            TemperatureDeltaConverter.convert(
                delta, self.hass.config.units.temperature_unit, CELSIUS
            ),
            3,
        )
        speed_count = max(1, round(100 / percentage_step))
        level = min(
            1 if difference <= FAN_SPEED_STEP else ceil(difference / FAN_SPEED_STEP),
            speed_count,
        )
        previous = self.target
        if previous is not None and previous[0] == mode and previous[1] is not None:
            previous_level = round(previous[1] * speed_count / 100)
            if 1 <= previous_level <= speed_count and (
                (
                    level > previous_level
                    and difference
                    <= previous_level * FAN_SPEED_STEP + FAN_SPEED_HYSTERESIS
                )
                or (
                    level < previous_level
                    and difference
                    > (previous_level - 1) * FAN_SPEED_STEP - FAN_SPEED_HYSTERESIS
                )
            ):
                level = previous_level
        return round(level * 100 / speed_count)

    @staticmethod
    def _percentage_matches(fan: State, percentage: int) -> bool:
        current = fan.attributes.get(ATTR_PERCENTAGE)
        step = fan.attributes.get(ATTR_PERCENTAGE_STEP)
        return (
            isinstance(current, (int, float))
            and isinstance(step, (int, float))
            and abs(float(current) - percentage) < float(step) / 2
        )

    @callback
    def _set_retry(self, mode: HVACMode) -> None:
        """Schedule one verification and retry for a fan command."""
        if self.retry_timer is not None or self.retry_used:
            return

        @callback
        def _run(_now) -> None:
            self.retry_timer = None
            self._spawn(self.sync(mode, retry=True))

        self.retry_timer = async_call_later(self.hass, self._interval, _run)

    @callback
    def cancel_retry(self) -> None:
        if self.retry_timer is not None:
            self.retry_timer()
            self.retry_timer = None
