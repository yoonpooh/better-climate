"""Climate platform for Better Climate."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from math import floor, isfinite
from time import monotonic, time
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_HVAC_ACTION,
    ATTR_HVAC_MODE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ATTR_TARGET_TEMP_STEP,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_NAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util.unit_conversion import (
    TemperatureConverter,
)

from .commands import SourceCommands
from .const import (
    CONF_BACKUP_SENSOR,
    CONF_COOLING_ENTITY,
    CONF_FAN,
    CONF_FORCE_OFFSET,
    CONF_HEATING_ENTITY,
    CONF_HEATING_FORCE_OFFSET,
    CONF_HEATING_HYSTERESIS,
    CONF_HEATING_INTERVAL,
    CONF_HYSTERESIS,
    CONF_MIN_COMMAND_INTERVAL,
    CONF_POWER_OFF_WHEN_COOLING_IDLE,
    CONF_SEASON,
    CONF_SENSOR_JUMP,
    CONF_SENSOR_TIMEOUT,
    CONF_TEMPERATURE_SENSOR,
    DEFAULT_FORCE_OFFSET,
    DEFAULT_HYSTERESIS,
    DEFAULT_MIN_COMMAND_INTERVAL,
    DOMAIN,
    SEASON_BOTH,
    SEASON_COOL,
    SEASON_HEAT,
)
from .control import (
    calculate_control,
    calculate_heating_control,
    round_and_clamp,
    select_heat_cool_mode,
)
from .fan import FanController
from .sensors import CELSIUS, RoomSensors
from .targets import TargetHistory

OFF_REACTIVATION_GUARD = 5
MAX_STALE_REOFFS = 3
ATTR_FAN_OWNED = "fan_owned"
ATTR_FAN_MANUAL_OFF_MODE = "fan_manual_off_mode"
ATTR_IDLE_SOURCE_MODE = "idle_source_mode"
ATTR_LAST_REQUESTED_MODE = "last_requested_mode"
ATTR_PENDING_OFF = "pending_off_sources"
ATTR_COOLING_RESTART_AT = "cooling_restart_at"
DEFAULT_TARGET_LOW = 22
SOURCE_OFF_RETRY_INTERVAL = 30
DEFAULT_TARGET_HIGH = 25
IDLE_COOLING_OFF_DELAY = 300
COOLING_RESTART_DELAY = 600
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities,
) -> None:
    """Set up a Better Climate entity."""
    async_add_entities([BetterClimate(hass, entry)])


class BetterClimate(ClimateEntity, RestoreEntity):
    """Coordinate cooling and optional heating from an external sensor."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"last_command_at", "last_valid_temperature_at"})

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the climate entity."""
        self.hass = hass
        self._entry = entry
        self._cooling_entity = entry.data[CONF_COOLING_ENTITY]
        self._heating_entity = entry.data.get(CONF_HEATING_ENTITY)
        self._sensor_entity = entry.data[CONF_TEMPERATURE_SENSOR]
        self._season = (
            entry.data.get(CONF_SEASON, SEASON_BOTH)
            if self._heating_entity
            else SEASON_COOL
        )
        self._hysteresis = float(entry.data.get(CONF_HYSTERESIS, DEFAULT_HYSTERESIS))
        self._force_offset = float(
            entry.data.get(CONF_FORCE_OFFSET, DEFAULT_FORCE_OFFSET)
        )
        self._min_command_interval = float(
            entry.data.get(CONF_MIN_COMMAND_INTERVAL, DEFAULT_MIN_COMMAND_INTERVAL)
        )
        self._heat_hysteresis = float(
            entry.data.get(CONF_HEATING_HYSTERESIS, self._hysteresis)
        )
        self._heat_offset = float(
            entry.data.get(CONF_HEATING_FORCE_OFFSET, self._force_offset)
        )
        self._heat_interval = float(
            entry.data.get(CONF_HEATING_INTERVAL, self._min_command_interval)
        )
        self._sensors = RoomSensors(
            hass,
            self._sensor_entity,
            entry.data.get(CONF_BACKUP_SENSOR),
            float(entry.data.get(CONF_SENSOR_TIMEOUT, 0)),
            float(entry.data.get(CONF_SENSOR_JUMP, 0)),
        )
        self._sensor_timer: Callable[[], None] | None = None
        self._sensor_signature: tuple[str, str, float | None] | None = None
        self._power_off_when_cooling_idle = bool(
            entry.data.get(CONF_POWER_OFF_WHEN_COOLING_IDLE, False)
        )
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.data[CONF_NAME],
            manufacturer="Better Climate",
        )
        self._target_temperature: float | None = None
        self._target_temperature_low: float | None = None
        self._target_temperature_high: float | None = None
        self._last_active_mode = (
            HVACMode.HEAT if self._season == SEASON_HEAT else HVACMode.COOL
        )
        self._last_requested_mode = self._last_active_mode
        self._heat_cool_enabled = False
        self._idle_source_mode: HVACMode | None = None
        self._cooling_required = False
        self._heating_required = False
        self._last_command_at = 0.0
        self._last_requested_temperature: float | None = None
        self._targets = TargetHistory()
        self._commands = SourceCommands(hass)
        self._off_guard_until = 0.0
        self._stale_reoff_count = 0
        self._temperature_commands_in_flight = 0
        self._recovering_sources: set[str] = set()
        self._fan = FanController(
            hass,
            entry.data.get(CONF_FAN),
            self._min_command_interval,
            active_mode=self._ceiling_fan_hvac_mode,
            room=lambda: self.native_current_temperature,
            target=self._control_target_for_mode,
            spawn=self._spawn,
        )
        self._removed = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._reconcile_scheduled = False
        self._reconcile_dirty = False
        self._reconcile_force = False
        self._pending_off: set[str] = set()
        self._blocked: str | None = None
        self._rejected_source: str | None = None
        self._last_target_source: str | None = None
        self._source_off_requested = False
        self._source_off_retry_timer: Callable[[], None] | None = None
        self._pending_timer: Callable[[], None] | None = None
        self._idle_cooling_off_timer: Callable[[], None] | None = None
        self._cooling_restart_timer: Callable[[], None] | None = None
        self._cooling_restart_at = 0.0
        self._control_lock = asyncio.Lock()
        self._transition_lock = asyncio.Lock()

    async def async_added_to_hass(self) -> None:
        """Restore state and start tracking source entities."""
        await super().async_added_to_hass()
        for sensor_id in self._sensors.ids:
            self._sensors.observe(sensor_id)
        restored = await self.async_get_last_state()
        if restored is not None:
            modes = self.hvac_modes
            self._heat_cool_enabled = (
                restored.state == HVACMode.HEAT_COOL and HVACMode.HEAT_COOL in modes
            )
            active = restored.attributes.get("last_active_mode", restored.state)
            if active in (HVACMode.HEAT, HVACMode.COOL) and active in modes:
                self._last_active_mode = HVACMode(active)
            requested = restored.attributes.get(
                ATTR_LAST_REQUESTED_MODE, restored.state
            )
            if requested in modes and requested != HVACMode.OFF:
                self._last_requested_mode = HVACMode(requested)
            idle = restored.attributes.get(ATTR_IDLE_SOURCE_MODE) or restored.state
            if (
                idle in (HVACMode.COOL, HVACMode.HEAT)
                and idle in modes
                and restored.state != HVACMode.OFF
            ):
                self._idle_source_mode = HVACMode(idle)
            unit = (
                restored.attributes.get("temperature_unit")
                or restored.attributes.get("target_unit")
                or self.native_temperature_unit
            )

            def restore_value(key: str) -> float | None:
                raw = restored.attributes.get(key)
                if not isinstance(raw, (int, float)) or not isfinite(raw):
                    return None
                try:
                    return self._normalize_target(
                        TemperatureConverter.convert(
                            float(raw), unit, self.native_temperature_unit
                        )
                    )
                except (TypeError, ValueError):
                    return None

            self._target_temperature = restore_value(ATTR_TEMPERATURE)
            self._target_temperature_low = restore_value(ATTR_TARGET_TEMP_LOW)
            self._target_temperature_high = restore_value(ATTR_TARGET_TEMP_HIGH)
            pending = restored.attributes.get(ATTR_PENDING_OFF)
            if restored.state == HVACMode.OFF and isinstance(pending, (list, tuple)):
                self._pending_off = self._stop_sources.intersection(pending)
                self._source_off_requested = bool(self._pending_off)
            restored_restart_at = restored.attributes.get(ATTR_COOLING_RESTART_AT)
            if isinstance(restored_restart_at, (int, float)) and isfinite(
                restored_restart_at
            ):
                self._cooling_restart_at = max(float(restored_restart_at), 0.0)
            self._fan.owned = (
                restored.attributes.get(ATTR_FAN_OWNED) is True
                and restored.attributes.get("fan", self._fan.entity_id)
                == self._fan.entity_id
            )
            restored_fan_manual_off_mode = restored.attributes.get(
                ATTR_FAN_MANUAL_OFF_MODE
            )
            if restored_fan_manual_off_mode in (HVACMode.COOL, HVACMode.HEAT):
                self._fan.manual_off_mode = HVACMode(restored_fan_manual_off_mode)

        self._ensure_target_temperature()
        self._ensure_target_range()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass,
                [
                    entity_id
                    for entity_id in (
                        self._cooling_entity,
                        self._heating_entity,
                        *self._sensors.ids,
                        self._fan.entity_id,
                    )
                    if entity_id is not None
                ],
                self._async_source_changed,
            )
        )
        if self._sensors.timeout or self._sensors.jump:
            self.async_on_remove(
                async_track_state_report_event(
                    self.hass, self._sensors.ids, self._sensor_reported
                )
            )
        self.async_on_remove(self._cancel_sensor_timer)
        self.async_on_remove(self._stop_tasks)
        self._update_sensor_timer()
        self.async_on_remove(self._cancel_pending_timer)
        self.async_on_remove(self._cancel_idle_cooling_off_timer)
        self.async_on_remove(self._cancel_cooling_restart_timer)
        self.async_on_remove(self._fan.cancel_retry)
        self.async_on_remove(self._cancel_source_off_retry)
        self._spawn(self._async_initialize_control())

    @property
    def _sources(self) -> tuple[str, ...]:
        return (
            (self._cooling_entity, self._heating_entity)
            if self._heating_entity
            else (self._cooling_entity,)
        )

    @property
    def _stop_sources(self) -> set[str]:
        """Still stop reachable off-season equipment if it unexpectedly powers up."""
        return {
            source
            for source in self._sources
            if self._is_available(self.hass.states.get(source))
            or (source == self._cooling_entity and self._season != SEASON_HEAT)
            or (source == self._heating_entity and self._season != SEASON_COOL)
        }

    @callback
    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Scope event-driven work to the entity, including a config reload."""
        if self._removed:
            coro.close()
            return
        task = self.hass.async_create_task(coro)
        if isinstance(task, asyncio.Task):
            self._tasks.add(task)
            generation = self._commands.generation

            @callback
            def done(finished: asyncio.Task[Any]) -> None:
                self._tasks.discard(finished)
                if finished.cancelled() or (err := finished.exception()) is None:
                    return
                if isinstance(err, HomeAssistantError):
                    self._command_failed(generation)
                    return
                _LOGGER.error("Unexpected controller error", exc_info=err)

            task.add_done_callback(done)

    def _command_failed(self, epoch: int) -> None:
        """Keep explicit failures visible and pace automatic recovery."""
        if not self._current_request(epoch):
            return
        self._blocked = "command_failed"
        if self.hvac_mode != HVACMode.OFF:
            self._set_pending_timer(SOURCE_OFF_RETRY_INTERVAL)
        self.async_write_ha_state()

    @callback
    def _stop_tasks(self) -> None:
        self._removed = True
        self._commands.interrupt()
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()

    @callback
    def _sensor_reported(self, event: Event[EventStateReportedData]) -> None:
        previous = self._sensor_signature
        self._sensors.observe(event.data["entity_id"])
        self._update_sensor_timer()
        if self._sensor_signature != previous:
            self._clear_recovered_start()
            self.async_write_ha_state()
            self._schedule_reconcile()

    @callback
    def _cancel_sensor_timer(self) -> None:
        if self._sensor_timer:
            self._sensor_timer()
            self._sensor_timer = None

    @callback
    def _update_sensor_timer(self) -> None:
        self._cancel_sensor_timer()
        selected = self._sensors.selected()
        self._sensor_signature = (selected.entity_id, selected.reason, selected.value)
        delay = self._sensors.next_check()
        if delay is None or self._removed:
            return

        @callback
        def expired(_now) -> None:
            self._sensor_timer = None
            self._update_sensor_timer()
            self.async_write_ha_state()
            self._schedule_reconcile()

        self._sensor_timer = async_call_later(self.hass, delay, expired)

    def _default_temperature(self, celsius: float) -> float:
        return TemperatureConverter.convert(
            celsius, CELSIUS, self.native_temperature_unit
        )

    @callback
    def _ensure_target_temperature(self) -> None:
        """Initialize the virtual target from the source or room sensor."""
        if self._target_temperature is not None or self.min_temp > self.max_temp:
            return
        source = (
            self._heating_source
            if self._season == SEASON_HEAT or self._source_hvac_mode() == HVACMode.HEAT
            else self._cooling_source
        )
        source_target = self._source_attribute(source, ATTR_TEMPERATURE)
        if isinstance(source_target, (int, float)) and isfinite(source_target):
            self._target_temperature = self._normalize_target(float(source_target))
            return
        if (room_temperature := self.native_current_temperature) is None:
            return
        step = self.target_temperature_step
        self._target_temperature = max(
            self.min_temp,
            min(
                self.max_temp,
                floor(room_temperature / step + 0.5) * step,
            ),
        )

    @callback
    def _ensure_target_range(self) -> None:
        """Initialize heat/cool bounds around the single target."""
        if HVACMode.HEAT_COOL not in self.hvac_modes:
            return
        step = self.target_temperature_step
        if self.max_temp - self.min_temp + 1e-6 < step:
            return
        low, high = self._target_temperature_low, self._target_temperature_high
        if low is not None and high is not None and low >= high:
            low = high = None
        low = self._normalize_target(
            low if low is not None else self._default_temperature(DEFAULT_TARGET_LOW)
        )
        high = self._normalize_target(
            high if high is not None else self._default_temperature(DEFAULT_TARGET_HIGH)
        )
        if high - low + 1e-6 < step:
            high = self._normalize_target(low + step)
            if high - low + 1e-6 < step:
                low = self._normalize_target(high - step)
        self._target_temperature_low, self._target_temperature_high = low, high

    @property
    def _cooling_source(self) -> State | None:
        return self.hass.states.get(self._cooling_entity)

    @property
    def _heating_source(self) -> State | None:
        if self._heating_entity is None:
            return None
        return self.hass.states.get(self._heating_entity)

    @property
    def available(self) -> bool:
        """Leave the HA stop service reachable when a room sensor fails."""
        return any(
            self._is_available(self.hass.states.get(src)) for src in self._sources
        )

    @staticmethod
    def _is_available(state: State | None) -> bool:
        return state is not None and state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )

    @property
    def native_current_temperature(self) -> float | None:
        """Return the best usable room reading in the HA unit."""
        return self._sensors.selected().value

    @property
    def native_target_temperature(self) -> float | None:
        """Return the virtual target temperature."""
        return self._target_temperature

    @property
    def native_target_temperature_low(self) -> float | None:
        """Return the automatic heating boundary."""
        return self._target_temperature_low

    @property
    def native_target_temperature_high(self) -> float | None:
        """Return the automatic cooling boundary."""
        return self._target_temperature_high

    @property
    def native_temperature_unit(self) -> str:
        """Return Home Assistant's configured temperature unit."""
        return self.hass.config.units.temperature_unit

    # The old names are defined only on HA versions that actually need them.
    if not TYPE_CHECKING and not hasattr(ClimateEntity, "native_temperature_unit"):
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature
        target_temperature_high = native_target_temperature_high
        target_temperature_low = native_target_temperature_low
        temperature_unit = native_temperature_unit

    @property
    def _range_sources(self) -> tuple[State | None, ...]:
        if self._season == SEASON_HEAT:
            return (self._heating_source,)
        if self._season == SEASON_COOL:
            return (self._cooling_source,)
        return (self._cooling_source, self._heating_source)

    @property
    def min_temp(self) -> float:
        return max(self._source_min_temp(state) for state in self._range_sources)

    @property
    def max_temp(self) -> float:
        return min(self._source_max_temp(state) for state in self._range_sources)

    @property
    def target_temperature_step(self) -> float:
        return max(
            self._source_temperature_step(state) for state in self._range_sources
        )

    def _source_min_temp(self, state: State | None) -> float:
        return self._source_float_attribute(
            state, ATTR_MIN_TEMP, self._default_temperature(16)
        )

    def _source_max_temp(self, state: State | None) -> float:
        return self._source_float_attribute(
            state, ATTR_MAX_TEMP, self._default_temperature(30)
        )

    def _source_temperature_step(self, state: State | None) -> float:
        step = self._source_float_attribute(state, ATTR_TARGET_TEMP_STEP, 0.5)
        return step if step > 0 else 0.5

    def _source_float_attribute(
        self, state: State | None, name: str, default: float
    ) -> float:
        """Return a finite numeric source capability."""
        try:
            value = float(self._source_attribute(state, name, default))
        except (TypeError, ValueError):
            return default
        return value if isfinite(value) else default

    def _normalize_target(self, value: float) -> float:
        """Normalize a virtual target to the shared source capabilities."""
        return round_and_clamp(
            value,
            minimum=self.min_temp,
            maximum=self.max_temp,
            step=self.target_temperature_step,
        )

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the active source mode."""
        if self._user_wants_sources_off():
            return HVACMode.OFF
        if self._heat_cool_enabled:
            return HVACMode.HEAT_COOL
        return self._source_hvac_mode() or self._idle_source_mode or HVACMode.OFF

    def _user_wants_sources_off(self) -> bool:
        """Return whether the virtual entity was turned off and has stayed off."""
        return self._source_off_requested

    def _off_guard_active(self) -> bool:
        """Return whether a just-finished off command can still echo back on."""
        return self._user_wants_sources_off() and (
            monotonic() < self._off_guard_until
            or self._temperature_commands_in_flight > 0
        )

    def _extend_off_guard(self) -> None:
        self._off_guard_until = max(
            self._off_guard_until, monotonic() + OFF_REACTIVATION_GUARD
        )

    def _is_stale_source_activation(self, event: Event[EventStateChangedData]) -> bool:
        """Return whether a source turned on as an echo of our own off or setpoint."""
        if not self._user_wants_sources_off():
            return False
        new_state = event.data["new_state"]
        if new_state is None or new_state.state in (
            HVACMode.OFF,
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        ):
            return False
        if self._off_guard_active():
            return True
        context = getattr(event, "context", None)
        context_id = getattr(context, "id", None)
        return bool(context_id and context_id in self._commands.contexts)

    def _source_hvac_mode(self) -> HVACMode | None:
        """Return the concrete active source mode."""
        cooling_active = (
            self._cooling_source is not None
            and self._cooling_source.state == HVACMode.COOL
        )
        heating_active = (
            self._heating_source is not None
            and self._heating_source.state == HVACMode.HEAT
        )
        if cooling_active and heating_active:
            return self._last_active_mode
        if cooling_active and self._season != SEASON_HEAT:
            return HVACMode.COOL
        if heating_active and self._season != SEASON_COOL:
            return HVACMode.HEAT
        return None

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return supported HVAC modes."""
        modes = [HVACMode.OFF]
        if self._season != SEASON_HEAT:
            modes.append(HVACMode.COOL)
        if self._heating_entity and self._season != SEASON_COOL:
            modes.append(HVACMode.HEAT)
            if self._season == SEASON_BOTH:
                modes.append(HVACMode.HEAT_COOL)
        return modes

    @property
    def hvac_action(self) -> HVACAction:
        """Return the active source action."""
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF
        active_mode = self._source_hvac_mode()
        if active_mode is None:
            return HVACAction.IDLE
        source = (
            self._cooling_source
            if active_mode == HVACMode.COOL
            else self._heating_source
        )
        action = source.attributes.get(ATTR_HVAC_ACTION) if source else None
        if isinstance(action, str):
            try:
                return HVACAction(action)
            except ValueError:
                pass
        if active_mode == HVACMode.COOL and self._cooling_required:
            return HVACAction.COOLING
        if active_mode == HVACMode.HEAT and self._heating_required:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Expose only the controls this wrapper owns."""
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if HVACMode.HEAT_COOL in self.hvac_modes:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        return features

    @property
    def _control_status(self) -> str:
        if self._pending_off:
            return "stop_pending"
        if self._blocked == "cooling_restart_delay":
            return "waiting_for_restart"
        if (
            self._blocked in ("room_sensor_missing", "source_temperature_missing")
            and self._source_hvac_mode() is not None
        ):
            return "fallback"
        if self._blocked:
            return "blocked"
        if self.hvac_mode == HVACMode.OFF:
            return "off"
        if self._cooling_required:
            return "cooling"
        if self._heating_required:
            return "heating"
        return "idle"

    @property
    def extra_state_attributes(self) -> dict:
        """Return diagnostic control state."""
        selected = self._sensors.selected()
        last = self._commands.last
        return {
            ATTR_PENDING_OFF: sorted(self._pending_off),
            "control_status": self._control_status,
            "blocked_reason": self._blocked,
            "sensor_used": selected.entity_id if selected.value is not None else None,
            "sensor_status": {r.entity_id: r.reason for r in self._sensors.readings()},
            "last_valid_temperature_at": self._sensors.last_valid.isoformat()
            if self._sensors.last_valid
            else None,
            "season": self._season,
            "target_unit": self.native_temperature_unit,
            "last_command_source": last.entity_id if last else None,
            "last_command_service": last.service if last else None,
            "last_command_result": last.result if last else None,
            "last_command_at": last.timestamp if last else None,
            "command_failures": dict(self._commands.failures),
            "off_retry_scheduled": self._source_off_retry_timer is not None,
            "temperature_update_pending": self._pending_timer is not None,
            "cooling_source": self._cooling_entity,
            "heating_source": self._heating_entity,
            "fan": self._fan.entity_id,
            ATTR_FAN_OWNED: self._fan.owned,
            ATTR_FAN_MANUAL_OFF_MODE: self._fan.manual_off_mode,
            "temperature_sensor": self._sensor_entity,
            "cooling_source_hvac_mode": self._state_value(self._cooling_source),
            "heating_source_hvac_mode": self._state_value(self._heating_source),
            "last_active_mode": self._last_active_mode,
            ATTR_LAST_REQUESTED_MODE: self._last_requested_mode,
            ATTR_IDLE_SOURCE_MODE: self._idle_source_mode,
            "cooling_required": self._cooling_required,
            "heating_required": self._heating_required,
            "command_temperature": self._active_source_temperature,
            "last_requested_temperature": (self._last_requested_temperature),
            CONF_POWER_OFF_WHEN_COOLING_IDLE: self._power_off_when_cooling_idle,
            ATTR_COOLING_RESTART_AT: self._cooling_restart_at or None,
        }

    @staticmethod
    def _state_value(state: State | None) -> str | None:
        return state.state if state is not None else None

    @property
    def _active_source_temperature(self) -> float | None:
        active_mode = self._source_hvac_mode()
        if active_mode == HVACMode.COOL:
            source = self._cooling_source
        elif active_mode == HVACMode.HEAT:
            source = self._heating_source
        else:
            return None
        value = self._source_attribute(source, ATTR_TEMPERATURE)
        return (
            float(value)
            if isinstance(value, (int, float)) and isfinite(value)
            else None
        )

    @staticmethod
    def _source_attribute(state: State | None, name: str, default=None):
        if state is None:
            return default
        return state.attributes.get(name, default)

    async def async_set_temperature(self, **kwargs) -> None:
        """Set the virtual room target."""
        requested_mode = kwargs.get(ATTR_HVAC_MODE)
        mode = None
        if requested_mode is not None:
            try:
                mode = HVACMode(requested_mode)
            except ValueError as err:
                raise HomeAssistantError("Invalid HVAC mode") from err
            if mode not in self.hvac_modes:
                raise HomeAssistantError(f"Unsupported HVAC mode: {mode}")
        target_low = kwargs.get(ATTR_TARGET_TEMP_LOW)
        target_high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        if target_low is not None or target_high is not None:
            if HVACMode.HEAT_COOL not in self.hvac_modes:
                raise HomeAssistantError(
                    "A target range requires both cooling and heating"
                )
            self._ensure_target_temperature()
            self._ensure_target_range()
            current_low = self._target_temperature_low
            current_high = self._target_temperature_high
            if current_low is None or current_high is None:
                raise HomeAssistantError("Target temperature range is unavailable")
            try:
                low = self._normalize_target(
                    float(target_low if target_low is not None else current_low)
                )
                high = self._normalize_target(
                    float(target_high if target_high is not None else current_high)
                )
            except (OverflowError, TypeError, ValueError) as err:
                raise HomeAssistantError("Invalid target temperature range") from err
            if high - low + 1e-6 < self.target_temperature_step:
                raise HomeAssistantError(
                    "Heating target must be lower than cooling target"
                )
            self._target_temperature_low = low
            self._target_temperature_high = high
            self.async_write_ha_state()
            if mode is not None:
                await self.async_set_hvac_mode(mode)
            elif self.hvac_mode == HVACMode.HEAT_COOL:
                await self._async_reconcile(force=True)
            return
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            if mode is not None:
                await self.async_set_hvac_mode(mode)
            return
        try:
            self._target_temperature = self._normalize_target(float(temperature))
        except (OverflowError, TypeError, ValueError) as err:
            raise HomeAssistantError("Invalid target temperature") from err
        self.async_write_ha_state()
        if mode is not None:
            await self.async_set_hvac_mode(mode)
        elif self.hvac_mode in (HVACMode.COOL, HVACMode.HEAT):
            await self._async_reconcile(force=True)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Accept intent synchronously. Older transitions must not commit over it."""
        if hvac_mode not in self.hvac_modes:
            raise HomeAssistantError(f"Unsupported HVAC mode: {hvac_mode}")
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return
        if hvac_mode != HVACMode.HEAT_COOL:
            self._check_interlock(hvac_mode)
            source = self.hass.states.get(self._source_id(hvac_mode))
            if self._state_value(source) != hvac_mode and (
                reason := self._missing_reading(source)
            ):
                self._blocked = reason
                self._rejected_source = self._source_id(hvac_mode)
                self.async_write_ha_state()
                raise HomeAssistantError(
                    "A room and device temperature are required to start"
                )
            # Once the old device stops, it must stay off if the new start fails.
            self._idle_source_mode = None
        self._commands.interrupt()
        self._cancel_source_off_retry()
        self._rejected_source = None
        self._blocked = None
        self._heat_cool_enabled = hvac_mode == HVACMode.HEAT_COOL
        self._last_requested_mode = hvac_mode
        if self._heat_cool_enabled:
            self._ensure_target_range()
            self.async_write_ha_state()
            await self._async_reconcile(force=True)
        elif hvac_mode == HVACMode.COOL:
            await self._async_activate_cooling()
        else:
            await self._async_activate_heating()

    async def async_turn_on(self) -> None:
        """Resume the last supported mode, including automatic operation."""
        mode = self._last_requested_mode
        if mode != HVACMode.HEAT_COOL or mode not in self.hvac_modes:
            mode = self._last_active_mode
        await self.async_set_hvac_mode(mode)

    def _source_id(self, mode: HVACMode) -> str:
        if mode == HVACMode.HEAT:
            if not self._heating_entity:
                raise HomeAssistantError("Heating is not configured")
            return self._heating_entity
        return self._cooling_entity

    def _opposite_id(self, mode: HVACMode) -> str | None:
        return self._heating_entity if mode == HVACMode.COOL else self._cooling_entity

    def _missing_reading(self, source: State | None) -> str | None:
        if self.native_current_temperature is None:
            return "room_sensor_missing"
        reading = self._source_attribute(source, "current_temperature")
        if not isinstance(reading, (float, int)) or not isfinite(reading):
            return "source_temperature_missing"
        return None

    def _clear_recovered_start(self) -> None:
        """Clear a rejected manual command's warning without queuing that command."""
        if not self._rejected_source:
            return
        source = self.hass.states.get(self._rejected_source)
        if not self._is_available(source):
            return
        if self._blocked in ("room_sensor_missing", "source_temperature_missing"):
            if self._missing_reading(source):
                return
            self._blocked = None
        elif self._blocked in ("source_unavailable", "opposite_unconfirmed"):
            self._blocked = None
        self._rejected_source = None

    def _check_interlock(self, mode: HVACMode) -> None:
        """Never assume an unconfirmed opposite is off in dual-source mode."""
        selected = self._source_id(mode)
        opposite = self._opposite_id(mode)
        if not self._is_available(self.hass.states.get(selected)):
            self._blocked = "source_unavailable"
            self._rejected_source = selected
            self.async_write_ha_state()
            raise HomeAssistantError(f"{selected} is unavailable")
        if (
            self._season == SEASON_BOTH
            and opposite
            and not self._is_available(self.hass.states.get(opposite))
        ):
            self._blocked = "opposite_unconfirmed"
            self._rejected_source = opposite
            self.async_write_ha_state()
            raise HomeAssistantError(f"Cannot confirm that {opposite} is off")

    async def _stop_opposite(self, mode: HVACMode) -> None:
        opposite = self._opposite_id(mode)
        if opposite is None:
            return
        if not self._is_available(self.hass.states.get(opposite)):
            # A single-season configuration explicitly excludes the isolated source.
            if self._season != SEASON_BOTH:
                return
            self._blocked = "opposite_unconfirmed"
            raise HomeAssistantError(f"Cannot confirm that {opposite} is off")
        await self._async_turn_source_off(opposite)

    def _current_request(self, epoch: int) -> bool:
        return (
            self._commands.generation == epoch
            and not self._removed
            and not self._source_off_requested
        )

    async def _async_activate_cooling(self, *, reconcile: bool = True) -> None:
        await self._activate(HVACMode.COOL, reconcile)

    async def _async_activate_heating(self, *, reconcile: bool = True) -> None:
        await self._activate(HVACMode.HEAT, reconcile)

    async def _activate(self, mode: HVACMode, reconcile: bool) -> None:
        epoch = self._commands.generation
        async with self._transition_lock:
            if not self._current_request(epoch):
                return
            try:
                if mode == HVACMode.COOL:
                    await self._async_activate_cooling_locked()
                else:
                    await self._async_activate_heating_locked()
            except HomeAssistantError:
                self._command_failed(epoch)
                raise
        if reconcile and self._current_request(epoch):
            await self._async_reconcile(force=True)

    async def _async_activate_cooling_locked(self) -> None:
        await self._activate_locked(HVACMode.COOL)

    async def _async_activate_heating_locked(self) -> None:
        await self._activate_locked(HVACMode.HEAT)

    async def _activate_locked(self, mode: HVACMode) -> None:
        """Confirm shutdown before startup and recheck intent after each wait."""
        epoch = self._commands.generation
        self._check_interlock(mode)
        self._cancel_idle_cooling_off_timer()
        self._cancel_pending_timer()
        if mode == HVACMode.COOL:
            self._heating_required = False
        else:
            self._cooling_required = False
            self._cancel_cooling_restart_timer()
        await self._stop_opposite(mode)
        if not self._current_request(epoch):
            return
        if mode == HVACMode.COOL and self._cooling_locked_out():
            self._idle_source_mode = mode
            self._last_active_mode = mode
            self._blocked = "cooling_restart_delay"
            self.async_write_ha_state()
            return
        await self._commands.set_mode(self._source_id(mode), mode)
        if not self._current_request(epoch):
            return
        if mode == HVACMode.COOL:
            self._cooling_restart_at = 0.0
            self._cancel_cooling_restart_timer()
        self._blocked = None
        self._last_active_mode = self._idle_source_mode = mode
        await self._fan.sync(mode, adopt=True)
        self.async_write_ha_state()

    def _cooling_locked_out(self) -> bool:
        return bool(
            self._power_off_when_cooling_idle
            and self._cooling_restart_at > time()
            and self._state_value(self._cooling_source) != HVACMode.COOL
        )

    def _mark_off(self) -> None:
        """Invalidate any active, queued or delayed control cycle before it can resume."""
        self._commands.interrupt()
        self._cancel_source_off_retry()
        self._source_off_requested = True
        self._rejected_source = None
        self._heat_cool_enabled = False
        self._idle_source_mode = None
        self._blocked = None
        self._stale_reoff_count = 0
        self._cooling_required = self._heating_required = False
        self._cancel_pending_timer()
        self._cancel_idle_cooling_off_timer()
        self._cancel_cooling_restart_timer()
        self._extend_off_guard()

    async def async_turn_off(self) -> None:
        """Send an explicit stop to every reachable source and remember outages."""
        self._mark_off()
        epoch = self._commands.generation
        cached_off = all(
            self._state_value(self.hass.states.get(src)) == HVACMode.OFF
            for src in self._sources
        )
        async with self._control_lock, self._transition_lock:
            if not self._source_off_requested or epoch != self._commands.generation:
                return
            self._heat_cool_enabled = False
            self._idle_source_mode = None
            self._pending_off.update(self._stop_sources)
            await self._async_turn_off_locked()
            if (
                cached_off
                and self._source_off_requested
                and epoch == self._commands.generation
            ):
                # One extra stop covers sources whose last reported state was stale.
                self._pending_off.update(self._stop_sources)
                self._set_source_off_retry()
                self.async_write_ha_state()

    async def _async_turn_off_locked(self) -> None:
        """Do not force a second stop on a device that already acknowledged it."""
        epoch = self._commands.generation
        pending = self._pending_off or self._stop_sources
        active = self._source_hvac_mode() or HVACMode.COOL
        order = sorted(self._sources, key=lambda src: src != self._source_id(active))
        reachable = [
            src
            for src in order
            if src in pending and self._is_available(self.hass.states.get(src))
        ]
        self._pending_off.update(pending)
        results = await asyncio.gather(
            *(self._async_turn_source_off(src, force=True) for src in reachable),
            return_exceptions=True,
        )
        if epoch != self._commands.generation or self._removed:
            return
        errors = []
        for src, result in zip(reachable, results, strict=True):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                errors.append(f"{src}: {result}")
            else:
                self._pending_off.discard(src)
        await self._fan.sync(HVACMode.OFF)
        if self._pending_off:
            self._set_source_off_retry()
        self.async_write_ha_state()
        if errors:
            raise HomeAssistantError(
                "Failed to turn off all climate sources: " + "; ".join(errors)
            )

    async def _async_turn_source_off(
        self, entity_id: str, *, force: bool = False
    ) -> None:
        """Turn off a source and confirm it is off before continuing."""
        await self._commands.set_mode(entity_id, HVACMode.OFF, force=force)

    async def _async_set_source_temperature(
        self, entity_id: str, temperature: float
    ) -> None:
        """Set and record a requested source temperature."""
        if self._user_wants_sources_off():
            return
        epoch = self._commands.generation
        expected = self._targets.record(entity_id, temperature)
        self._temperature_commands_in_flight += 1
        try:
            await self._commands.set_target(entity_id, temperature)
        except (Exception, asyncio.CancelledError) as err:
            self._targets.discard(entity_id, expected)
            if isinstance(err, HomeAssistantError):
                self._command_failed(epoch)
            raise
        finally:
            self._temperature_commands_in_flight -= 1
            if self._user_wants_sources_off():
                self._extend_off_guard()
                self._targets.clear(entity_id)
        self._last_requested_temperature = temperature

    @callback
    def _async_source_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        if entity_id == self._fan.entity_id:
            self._fan.observe(event)
            self.async_write_ha_state()
            return
        if entity_id in self._sensors.ids:
            self._sensors.observe(entity_id)
            self._update_sensor_timer()
            self._clear_recovered_start()
            self.async_write_ha_state()
            self._schedule_reconcile()
            return
        self._clear_recovered_start()
        mode_changed = self._sync_mode_from_event(event)
        new_state = event.data["new_state"]
        if (
            self._user_wants_sources_off()
            and entity_id in (self._cooling_entity, self._heating_entity)
            and new_state is not None
            and new_state.state not in (HVACMode.OFF, STATE_UNKNOWN, STATE_UNAVAILABLE)
        ):
            target_changed = False
        else:
            target_changed = (
                False if mode_changed is None else self._sync_target_from_event(event)
            )
        self.async_write_ha_state()
        if entity_id in (self._cooling_entity, self._heating_entity):
            self._spawn(
                self._async_sync_source(
                    entity_id, force=mode_changed is True or target_changed
                )
            )
        else:
            self._schedule_reconcile()

    @callback
    def _sync_mode_from_event(self, event: Event[EventStateChangedData]) -> bool | None:
        """Distinguish a remote control from our own transitions and outages."""
        entity_id = event.data["entity_id"]
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if (
            entity_id not in self._sources
            or new_state is None
            or not self._is_available(new_state)
        ):
            return False
        if old_state is not None and old_state.state == new_state.state:
            return False
        context = event.context
        if self._commands.is_echo(event, new_state.state):
            return None
        if old_state is None or not self._is_available(old_state):
            # A reconnect is neither a user mode selection nor confirmation of a new setpoint.
            return False
        if not context.user_id and self._is_stale_source_activation(event):
            return False

        mode = HVACMode.COOL if entity_id == self._cooling_entity else HVACMode.HEAT
        if mode not in self.hvac_modes:
            return False
        if new_state.state == HVACMode.OFF:
            if self._source_off_requested or old_state.state != mode:
                return False
            if self._source_hvac_mode() not in (None, mode):
                return False
            self._last_requested_mode = mode
            self._mark_off()
            return True

        self._commands.interrupt()
        self._cancel_source_off_retry()
        self._cancel_pending_timer()
        self._cancel_idle_cooling_off_timer()
        self._cancel_cooling_restart_timer()
        self._blocked = None
        self._heat_cool_enabled = False
        self._idle_source_mode = None
        self._cooling_required = self._heating_required = False
        if new_state.state == mode:
            self._idle_source_mode = self._last_active_mode = (
                self._last_requested_mode
            ) = mode
            if mode == HVACMode.COOL:
                self._cooling_restart_at = 0.0
        return True

    @callback
    def _sync_target_from_event(self, event: Event[EventStateChangedData]) -> bool:
        """Adopt target changes made through an original source entity."""
        entity_id = event.data["entity_id"]
        if entity_id not in (self._cooling_entity, self._heating_entity):
            return False

        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        if not self._is_available(old_state):
            self._recovering_sources.add(entity_id)
        if (
            new_state is None
            or not self._is_available(new_state)
            or self._source_off_requested
        ):
            return False
        mode = HVACMode.COOL if entity_id == self._cooling_entity else HVACMode.HEAT
        if mode not in self.hvac_modes:
            return False
        if old_state is None or not self._is_available(old_state):
            return False
        if self._transition_lock.locked() and old_state.state != new_state.state:
            return False
        old_target = old_state.attributes.get(ATTR_TEMPERATURE)
        new_target = new_state.attributes.get(ATTR_TEMPERATURE)
        if not isinstance(new_target, (int, float)):
            return False
        new_target = float(new_target)
        if not isfinite(new_target):
            return False
        if entity_id in self._recovering_sources:
            self._recovering_sources.remove(entity_id)
            if not event.context.user_id:
                return False

        step = self._source_temperature_step(new_state)
        old_value = float(old_target) if isinstance(old_target, (int, float)) else None
        if not self._targets.adopt(
            entity_id, old_value, new_target, step, manual=bool(event.context.user_id)
        ):
            return False
        if self.min_temp >= self.max_temp:
            return False
        normalized_target = self._normalize_target(new_target)
        if self._heat_cool_enabled:
            self._ensure_target_range()
            low, high = self._target_temperature_low, self._target_temperature_high
            if low is None or high is None:
                return False
            if entity_id == self._cooling_entity:
                if normalized_target <= low:
                    return False
                self._target_temperature_high = normalized_target
            else:
                if normalized_target >= high:
                    return False
                self._target_temperature_low = normalized_target
        else:
            self._target_temperature = normalized_target
        return True

    async def _sync_stopped_source(self, entity_id: str, state: State | None) -> None:
        """Check an offline device on recovery and suppress late power-on echoes."""
        if state is not None and self._is_available(state):
            if state.state == HVACMode.OFF:
                self._pending_off.discard(entity_id)
                if not self._pending_off and self._source_off_retry_timer:
                    self._source_off_retry_timer()
                    self._source_off_retry_timer = None
            elif (
                entity_id not in self._pending_off
                or self._source_off_retry_timer is None
                or entity_id not in self._commands.failures
            ):
                self._pending_off.add(entity_id)
                if self._stale_reoff_count < MAX_STALE_REOFFS:
                    self._stale_reoff_count += 1
                    try:
                        await self._async_turn_source_off(entity_id, force=True)
                    except HomeAssistantError:
                        self._set_source_off_retry()
                    else:
                        self._pending_off.discard(entity_id)
                else:
                    self._set_source_off_retry()
        if self._source_off_requested:
            await self._fan.sync(HVACMode.OFF)
            self.async_write_ha_state()

    async def _async_sync_source(self, entity_id: str, *, force: bool = False) -> None:
        """Enforce one active source without treating an outage as a manual stop."""
        epoch = self._commands.generation
        async with self._transition_lock:
            if self._removed or epoch != self._commands.generation:
                return
            state = self.hass.states.get(entity_id)
            if self._user_wants_sources_off():
                await self._sync_stopped_source(entity_id, state)
                return
            mode = HVACMode.COOL if entity_id == self._cooling_entity else HVACMode.HEAT
            active = self._source_hvac_mode()
            if state is not None and state.state == mode and active == mode:
                if not self._heat_cool_enabled or self._idle_source_mode is None:
                    self._last_active_mode = self._idle_source_mode = mode
                if mode == HVACMode.COOL:
                    self._heating_required = False
                else:
                    self._cooling_required = False
            elif mode == HVACMode.COOL:
                self._cooling_required = False
            else:
                self._heating_required = False

            if self._blocked == "command_failed" and self._pending_timer and not force:
                return
            # When two devices report active, prefer the last requested or adopted
            # mode. An update from the other device can be a delayed reconnect.
            if active is not None:
                opposite = self._opposite_id(active)
                if opposite and self._is_available(self.hass.states.get(opposite)):
                    await self._async_turn_source_off(opposite)
            if not self._current_request(epoch):
                return
            await self._fan.sync()
            self.async_write_ha_state()
        if self._current_request(epoch):
            await self._async_reconcile(force=force)

    async def _async_initialize_control(self) -> None:
        """Honor unfinished shutdowns before considering restored operation."""
        if self._source_off_requested:
            self._pending_off.update(
                src
                for src in self._stop_sources
                if self._state_value(self.hass.states.get(src)) != HVACMode.OFF
            )
            await self._async_retry_turn_off()
            return
        epoch = self._commands.generation
        async with self._transition_lock:
            if not self._current_request(epoch):
                return
            self._ensure_target_temperature()
            active = self._source_hvac_mode()
            if active is not None:
                self._last_active_mode = self._idle_source_mode = active
                opposite = self._opposite_id(active)
                if opposite and self._is_available(self.hass.states.get(opposite)):
                    await self._async_turn_source_off(opposite)
            if not self._current_request(epoch):
                return
            await self._fan.sync()
            self.async_write_ha_state()
        if self._current_request(epoch):
            await self._async_reconcile(force=True)

    @callback
    def _schedule_reconcile(self, force: bool = False) -> None:
        """Collapse sensor bursts and keep the strongest pending request."""
        if self._removed:
            return
        self._reconcile_dirty = True
        self._reconcile_force |= force
        if not self._reconcile_scheduled:
            self._reconcile_scheduled = True
            self._spawn(self._run_scheduled())

    async def _run_scheduled(self) -> None:
        try:
            while self._reconcile_dirty and not self._removed:
                force = self._reconcile_force
                self._reconcile_dirty = self._reconcile_force = False
                await self._async_reconcile(force=force)
        finally:
            self._reconcile_scheduled = False

    def _desired_mode(self) -> HVACMode | None:
        """Make the automatic decision from the latest sample inside the lock."""
        if not self._heat_cool_enabled:
            return self.hvac_mode
        active = self._source_hvac_mode() or self._idle_source_mode
        room = self.native_current_temperature
        low, high = self._target_temperature_low, self._target_temperature_high
        if room is None or low is None or high is None:
            return active
        return HVACMode(
            select_heat_cool_mode(
                room_temperature=room,
                target_low=low,
                target_high=high,
                hysteresis=self._hysteresis,
                heating_hysteresis=self._heat_hysteresis,
                active_mode=active,
                last_active_mode=self._last_active_mode,
            )
        )

    async def _wait_for_source(
        self, mode: HVACMode, epoch: int, reason: str | None
    ) -> None:
        """Release the outgoing appliance even when its replacement cannot run."""
        async with self._transition_lock:
            if not self._current_request(epoch):
                return
            opposite = self._opposite_id(mode)
            if opposite and self._is_available(self.hass.states.get(opposite)):
                await self._async_turn_source_off(opposite)
            if not self._current_request(epoch):
                return
            self._cancel_pending_timer()
            self._cancel_idle_cooling_off_timer()
            self._idle_source_mode = mode
            self._blocked = reason
            if reason == "cooling_restart_delay":
                self._set_cooling_restart_timer(
                    max(0, self._cooling_restart_at - time())
                )
            else:
                self._cancel_cooling_restart_timer()
            self.async_write_ha_state()

    async def _async_reconcile(self, force: bool = False) -> None:
        """Serialize decisions and discard work superseded by a newer request."""
        epoch = self._commands.generation
        async with self._control_lock:
            if not self._current_request(epoch):
                return
            if self._blocked == "command_failed" and self._pending_timer and not force:
                return
            self._ensure_target_temperature()
            self._ensure_target_range()
            mode = self._desired_mode()
            if mode != HVACMode.COOL:
                self._cooling_required = False
                self._cancel_idle_cooling_off_timer()
                self._cancel_cooling_restart_timer()
            if mode != HVACMode.HEAT:
                self._heating_required = False
            if mode not in (HVACMode.COOL, HVACMode.HEAT):
                if self._heat_cool_enabled and self.native_current_temperature is None:
                    self._blocked = "room_sensor_missing"
                    self.async_write_ha_state()
                else:
                    self._clear_recovered_start()
                return
            source_id = self._source_id(mode)
            source = self.hass.states.get(source_id)
            if source is None or not self._is_available(source):
                self._cooling_required = self._heating_required = False
                await self._wait_for_source(mode, epoch, "source_unavailable")
                return

            opposite = self._opposite_id(mode)
            if source.state == mode and opposite:
                other = self.hass.states.get(opposite)
                if (
                    self._is_available(other)
                    and self._state_value(other) != HVACMode.OFF
                ):
                    async with self._transition_lock:
                        if not self._current_request(epoch):
                            return
                        await self._async_turn_source_off(opposite)
                    if not self._current_request(epoch):
                        return
            target = self._control_target_for_mode(mode)
            if (
                target is None
                or self.max_temp - self.min_temp + 1e-6 < self.target_temperature_step
            ):
                self._blocked = "invalid_target_range"
                self.async_write_ha_state()
                return
            normalized = self._normalize_target(target)
            if normalized != target:
                if not self._heat_cool_enabled:
                    self._target_temperature = normalized
                elif mode == HVACMode.COOL:
                    self._target_temperature_high = normalized
                else:
                    self._target_temperature_low = normalized

            room = self.native_current_temperature
            internal = source.attributes.get("current_temperature")
            if (
                room is None
                or not isinstance(internal, (float, int))
                or not isfinite(internal)
            ):
                self._cooling_required = self._heating_required = False
                self._cancel_idle_cooling_off_timer()
                self._cancel_cooling_restart_timer()
                reason = (
                    "room_sensor_missing"
                    if room is None
                    else "source_temperature_missing"
                )
                if source.state != mode:
                    await self._wait_for_source(mode, epoch, reason)
                    return
                self._blocked = reason
                await self._async_fallback_to_source_thermostat(mode, source)
                return

            step = self._source_temperature_step(source)
            if mode == HVACMode.COOL:
                cooling = calculate_control(
                    room_temperature=room,
                    target_temperature=normalized,
                    internal_temperature=internal,
                    cooling_required=self._cooling_required,
                    hysteresis=self._hysteresis,
                    force_offset=self._force_offset,
                    minimum=self._source_min_temp(source),
                    maximum=self._source_max_temp(source),
                    step=step,
                )
                self._cooling_required = cooling.cooling_required
                command = cooling.command_temperature
                interval = self._min_command_interval
            else:
                heating = calculate_heating_control(
                    room_temperature=room,
                    target_temperature=normalized,
                    internal_temperature=internal,
                    heating_required=self._heating_required,
                    hysteresis=self._heat_hysteresis,
                    force_offset=self._heat_offset,
                    minimum=self._source_min_temp(source),
                    maximum=self._source_max_temp(source),
                    step=step,
                )
                self._heating_required = heating.heating_required
                command = heating.command_temperature
                interval = self._heat_interval

            self._blocked = None
            if mode == HVACMode.COOL and self._power_off_when_cooling_idle:
                if self._cooling_required:
                    self._cancel_idle_cooling_off_timer()
                elif source.state == HVACMode.COOL:
                    self._set_idle_cooling_off_timer()
                else:
                    await self._wait_for_source(mode, epoch, None)
                    await self._fan.sync()
                    return
                if self._cooling_locked_out():
                    await self._wait_for_source(mode, epoch, "cooling_restart_delay")
                    return

            activating = source.state != mode
            if activating:
                opposite = self._opposite_id(mode)
                if (
                    self._season == SEASON_BOTH
                    and opposite
                    and not self._is_available(self.hass.states.get(opposite))
                ):
                    await self._wait_for_source(mode, epoch, "opposite_unconfirmed")
                    return
                if mode == HVACMode.COOL:
                    await self._async_activate_cooling(reconcile=False)
                else:
                    await self._async_activate_heating(reconcile=False)
                if not self._current_request(epoch) or self._blocked:
                    return
                self._idle_source_mode = mode
            else:
                await self._fan.sync(mode)
            if not self._current_request(epoch):
                return
            live = self.hass.states.get(source_id)
            # A device acknowledgement or fan service can take several seconds.
            # Do not send an obsolete forced target if the inputs changed meanwhile.
            if (
                self.native_current_temperature != room
                or self._source_attribute(live, "current_temperature") != internal
                or not self._is_available(live)
                or self._control_target_for_mode(mode) != normalized
            ):
                self._schedule_reconcile(force=True)
                return
            self.async_write_ha_state()
            current_command = self._source_attribute(live, ATTR_TEMPERATURE)
            if (
                isinstance(current_command, (int, float))
                and isfinite(current_command)
                and self._targets.applied(
                    source_id, float(current_command), command, step
                )
            ):
                self._cancel_pending_timer()
                return
            elapsed = monotonic() - self._last_command_at
            if (
                not force
                and not activating
                and self._last_target_source == source_id
                and elapsed < interval
            ):
                self._set_pending_timer(interval - elapsed)
                self.async_write_ha_state()
                return
            self._cancel_pending_timer()
            await self._async_set_source_temperature(source_id, command)
            self._last_command_at = monotonic()
            self._last_target_source = source_id
            self.async_write_ha_state()

    def _control_target_for_mode(self, mode: HVACMode) -> float | None:
        """Return the target used by the concrete source."""
        if self.hvac_mode == HVACMode.HEAT_COOL:
            return (
                self._target_temperature_high
                if mode == HVACMode.COOL
                else self._target_temperature_low
            )
        return self._target_temperature

    async def _async_fallback_to_source_thermostat(
        self, mode: HVACMode, source: State
    ) -> None:
        """Remove forced setpoints when external control data is unavailable."""
        target = self._control_target_for_mode(mode)
        if target is None:
            return
        self._cancel_pending_timer()
        self._cooling_required = False
        self._heating_required = False
        if source.state != mode:
            self.async_write_ha_state()
            return
        fallback = round_and_clamp(
            target,
            minimum=self._source_min_temp(source),
            maximum=self._source_max_temp(source),
            step=self._source_temperature_step(source),
        )
        current = source.attributes.get(ATTR_TEMPERATURE)
        source_entity = (
            self._cooling_entity if mode == HVACMode.COOL else self._heating_entity
        )
        if source_entity is None:
            return
        source_step = self._source_temperature_step(source)
        if isinstance(current, (int, float)) and self._targets.applied(
            source_entity, float(current), fallback, source_step
        ):
            self.async_write_ha_state()
            return
        if self._user_wants_sources_off():
            return
        await self._async_set_source_temperature(source_entity, fallback)
        self._last_command_at = monotonic()
        self._last_target_source = source_entity
        self.async_write_ha_state()

    @callback
    def _set_pending_timer(self, delay: float) -> None:
        if self._pending_timer is not None:
            return

        @callback
        def _run(_now) -> None:
            self._pending_timer = None
            self._schedule_reconcile()

        self._pending_timer = async_call_later(self.hass, delay, _run)

    @callback
    def _cancel_pending_timer(self) -> None:
        if self._pending_timer is not None:
            self._pending_timer()
            self._pending_timer = None

    @callback
    def _set_idle_cooling_off_timer(
        self, delay: float = IDLE_COOLING_OFF_DELAY
    ) -> None:
        if self._idle_cooling_off_timer is not None:
            return

        @callback
        def _run(_now) -> None:
            self._idle_cooling_off_timer = None
            self._spawn(self._async_power_off_idle_cooling())

        self._idle_cooling_off_timer = async_call_later(self.hass, delay, _run)

    @callback
    def _cancel_idle_cooling_off_timer(self) -> None:
        if self._idle_cooling_off_timer is not None:
            self._idle_cooling_off_timer()
            self._idle_cooling_off_timer = None

    async def _async_power_off_idle_cooling(self) -> None:
        async with self._control_lock, self._transition_lock:
            room = self.native_current_temperature
            target = self._control_target_for_mode(HVACMode.COOL)
            if (
                not self._power_off_when_cooling_idle
                or self.hvac_mode not in (HVACMode.COOL, HVACMode.HEAT_COOL)
                or self._idle_source_mode != HVACMode.COOL
                or self._cooling_source is None
                or self._cooling_source.state != HVACMode.COOL
                or room is None
                or target is None
                or room >= target + self._hysteresis
                or self._cooling_required
            ):
                return
            try:
                await self._async_turn_source_off(self._cooling_entity)
            except HomeAssistantError:
                self._set_idle_cooling_off_timer(SOURCE_OFF_RETRY_INTERVAL)
                return
            self._cooling_restart_at = time() + COOLING_RESTART_DELAY
            self.async_write_ha_state()

    @callback
    def _set_cooling_restart_timer(self, delay: float) -> None:
        if self._cooling_restart_timer is not None:
            return

        @callback
        def _run(_now) -> None:
            self._cooling_restart_timer = None
            self._schedule_reconcile(force=True)

        self._cooling_restart_timer = async_call_later(self.hass, delay, _run)

    @callback
    def _cancel_cooling_restart_timer(self) -> None:
        if self._cooling_restart_timer is not None:
            self._cooling_restart_timer()
            self._cooling_restart_timer = None

    @callback
    def _set_source_off_retry(self) -> None:
        """Retry reachable failures. An offline device wakes us on recovery."""
        if (
            not self._source_off_requested
            or self._removed
            or self._source_off_retry_timer is not None
        ):
            return
        if not any(
            self._is_available(self.hass.states.get(src)) for src in self._pending_off
        ):
            return

        @callback
        def _run(_now) -> None:
            self._source_off_retry_timer = None
            self._spawn(self._async_retry_turn_off())

        self._source_off_retry_timer = async_call_later(
            self.hass, SOURCE_OFF_RETRY_INTERVAL, _run
        )

    async def _async_retry_turn_off(self) -> None:
        epoch = self._commands.generation
        async with self._transition_lock:
            if (
                not self._source_off_requested
                or epoch != self._commands.generation
                or not self._pending_off
                or self._removed
            ):
                return
            if self._source_off_retry_timer:
                self._source_off_retry_timer()
                self._source_off_retry_timer = None
            try:
                await self._async_turn_off_locked()
            except HomeAssistantError:
                # Failed sources have already scheduled their next attempt.
                self._set_source_off_retry()

    @callback
    def _cancel_source_off_retry(self) -> None:
        self._source_off_requested = False
        self._pending_off.clear()
        if self._source_off_retry_timer is not None:
            self._source_off_retry_timer()
            self._source_off_retry_timer = None

    def _ceiling_fan_hvac_mode(self) -> HVACMode | None:
        """Do not change fan ownership when a source temporarily disappears."""
        if self._source_off_requested:
            return HVACMode.OFF
        if (active := self._source_hvac_mode()) is not None:
            return active
        if all(
            self._state_value(source) == HVACMode.OFF for source in self._range_sources
        ):
            return self._idle_source_mode or HVACMode.OFF
        return None
