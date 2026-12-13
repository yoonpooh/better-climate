"""Climate device commands, acknowledgement waits and delayed mode echoes."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from time import monotonic
from typing import Any

from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

SOURCE_STATE_TIMEOUT = 30
MODE_ECHO_WINDOW = 120


@dataclass(frozen=True, slots=True)
class CommandRecord:
    """Result of the last completed service call, with no service data or context."""

    entity_id: str
    service: str
    result: str
    timestamp: str


class SourceCommands:
    """Wait for power changes, independently for each device."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.contexts: deque[str] = deque(maxlen=16)
        self._expected: dict[str, tuple[HVACMode, float]] = {}
        self._waiting: set[asyncio.Future[None]] = set()
        self._powering_on: set[str] = set()
        self.generation = 0
        self.last: CommandRecord | None = None
        self.failures: dict[str, str] = {}

    def interrupt(self) -> None:
        """Release acknowledgement waits on a newer request or unload."""
        self.generation += 1
        for waiter in self._waiting:
            if not waiter.done():
                waiter.set_result(None)

    def expect_mode(self, entity_id: str, mode: HVACMode) -> None:
        self._expected[entity_id] = (mode, monotonic())

    def is_echo(self, event: Event[EventStateChangedData], mode: str) -> bool:
        """Also recognize contextless MQTT responses and native startup modes."""
        source = event.data["entity_id"]
        expected = self._expected.get(source)
        matched = False
        if expected is not None:
            expired = monotonic() - expected[1] > MODE_ECHO_WINDOW
            matched = mode == expected[0] and not expired
            if expired or matched:
                self._expected.pop(source, None)
        if event.context.id in self.contexts:
            return True
        if event.context.user_id:
            return False
        return matched or (source in self._powering_on and mode != HVACMode.OFF)

    async def set_target(self, entity_id: str, temperature: float) -> None:
        """A setpoint can be quantized by the device. Track its report separately."""
        await self._call(entity_id, "set_temperature", {ATTR_TEMPERATURE: temperature})

    async def set_mode(
        self, entity_id: str, mode: HVACMode, *, force: bool = False
    ) -> None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            raise HomeAssistantError(f"{entity_id} is unavailable")
        if not force and state.state == mode:
            return
        if state.state != mode:
            self.expect_mode(entity_id, mode)
        else:
            self._expected.pop(entity_id, None)
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0) or 0
        try:
            if mode == HVACMode.OFF and features & ClimateEntityFeature.TURN_OFF:
                await self._call(entity_id, SERVICE_TURN_OFF, {}, mode)
                return
            if (
                mode != HVACMode.OFF
                and state.state == HVACMode.OFF
                and features & ClimateEntityFeature.TURN_ON
            ):
                self._powering_on.add(entity_id)
                try:
                    if not await self._call(entity_id, SERVICE_TURN_ON, {}, mode):
                        return
                finally:
                    self._powering_on.discard(entity_id)
                current = self.hass.states.get(entity_id)
                if current is not None and current.state == mode:
                    return
            await self._call(entity_id, "set_hvac_mode", {"hvac_mode": mode}, mode)
        except (Exception, asyncio.CancelledError):
            self._expected.pop(entity_id, None)
            raise

    async def _call(
        self,
        entity_id: str,
        service: str,
        data: dict[str, Any],
        mode: HVACMode | None = None,
    ) -> bool:
        """Bound service time and confirmation time together."""
        context = Context()
        self.contexts.append(context.id)
        generation = self.generation
        result = "sent"
        try:
            async with asyncio.timeout(SOURCE_STATE_TIMEOUT):
                await self.hass.services.async_call(
                    "climate",
                    service,
                    {"entity_id": entity_id, **data},
                    blocking=True,
                    context=context,
                )
                if mode is not None and generation == self.generation:
                    await self._confirm(
                        entity_id, mode, service == SERVICE_TURN_ON, generation
                    )
                    result = "confirmed"
                if generation != self.generation:
                    result = "superseded"
                    return False
                self.failures.pop(entity_id, None)
                return True
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except TimeoutError as err:
            result = self.failures[entity_id] = "timeout"
            raise HomeAssistantError(
                f"{entity_id} did not confirm {service} in time"
            ) from err
        except Exception as err:
            result = self.failures[entity_id] = "failed"
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(
                f"{entity_id} could not complete {service}"
            ) from err
        finally:
            self.last = CommandRecord(
                entity_id, service, result, dt_util.utcnow().isoformat()
            )

    async def _confirm(
        self, entity_id: str, mode: HVACMode, power_on: bool, generation: int
    ) -> None:
        """Use the current state even when an older confirmation is already queued."""

        def confirmed() -> bool:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                raise HomeAssistantError(
                    f"{entity_id} disconnected during a mode change"
                )
            return state.state != HVACMode.OFF if power_on else state.state == mode

        while generation == self.generation and not confirmed():
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()

            @callback
            def changed(
                _event: Event[EventStateChangedData],
                waiter: asyncio.Future[None] = waiter,
            ) -> None:
                if not waiter.done():
                    waiter.set_result(None)

            remove = async_track_state_change_event(self.hass, [entity_id], changed)
            self._waiting.add(waiter)
            try:
                await waiter
            finally:
                self._waiting.discard(waiter)
                remove()
