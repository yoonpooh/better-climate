"""End-to-end state events with an isolated HA service registry and fake devices."""

import asyncio
import tempfile
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import service

from custom_components.better_climate.climate import BetterClimate

AC = "climate.ac"
HEAT = "climate.heater"
ROOM = "sensor.room"
SPARE = "sensor.spare"
VIRTUAL = "climate.comfort"


class DeviceEvents(unittest.IsolatedAsyncioTestCase):
    """Service calls must converge after all resulting state events are delivered."""

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.calls = []
        self.contexts = []
        self.pause = None
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.unresponsive = set()
        self.no_ack = set()
        self.features = int(ClimateEntityFeature.TARGET_TEMPERATURE)
        for name in ("turn_off", "turn_on", "set_temperature", "set_hvac_mode"):
            self.hass.services.async_register("climate", name, self.appliance)
        for source, mode in [(AC, "cool"), (HEAT, "heat")]:
            self.hass.states.async_set(
                source,
                "off",
                {
                    "current_temperature": 25,
                    "temperature": 24,
                    "min_temp": 18 if source == AC else 5,
                    "max_temp": 30 if source == AC else 40,
                    "target_temp_step": 0.5,
                    "supported_features": self.features,
                    "hvac_modes": ["off", mode],
                },
            )
        for sensor, reading in [(ROOM, "24"), (SPARE, "22")]:
            self.hass.states.async_set(
                sensor,
                reading,
                {"unit_of_measurement": "°C", "device_class": "temperature"},
            )

    def change(self, entity_id, value=None, *, context=None, **attrs):
        state = self.hass.states.get(entity_id)
        self.hass.states.async_set(
            entity_id,
            state.state if value is None else value,
            {**state.attributes, **attrs},
            context=context,
        )

    async def appliance(self, call):
        data = call.data
        entity_id = data["entity_id"]
        value = data.get("hvac_mode", data.get("temperature", call.service))
        self.calls.append((entity_id, value))
        self.contexts.append(call.context)
        if self.pause == (entity_id, value):
            self.pause = None
            self.entered.set()
            await self.resume.wait()
        if (entity_id, value) in self.no_ack:
            self.entered.set()
            return
        if entity_id in self.unresponsive:
            raise HomeAssistantError("temporary service failure")
        if self.hass.states.get(entity_id).state == "unavailable":
            return
        if call.service == "set_temperature":
            self.change(entity_id, context=call.context, temperature=value)
            return
        if call.service == "turn_on":
            value = "heat" if entity_id == HEAT else "cool"
        elif call.service == "turn_off":
            value = "off"
        self.change(entity_id, value, context=call.context)

    async def flush(self):
        async with asyncio.timeout(2):
            await self.hass.async_block_till_done()

    async def boot(self, *, restored=None, **options):
        config = {
            "name": "Comfort",
            "cooling_entity": AC,
            "heating_entity": HEAT,
            "temperature_sensor": ROOM,
            "hysteresis": 0.5,
            "force_offset": 0.5,
            "min_command_interval": 10,
        }
        config.update(options)
        self.entity = BetterClimate(
            self.hass, SimpleNamespace(entry_id="test", data=config)
        )
        self.entity.entity_id = VIRTUAL
        self.entity.async_get_last_state = AsyncMock(return_value=restored)
        self.entity.async_write_ha_state = lambda: None
        self.addCleanup(self.cleanup_entity)
        await self.entity.async_added_to_hass()
        await self.flush()
        self.calls.clear()
        self.contexts.clear()

    def cleanup_entity(self):
        for remove in reversed(self.entity._on_remove or []):
            remove()
        self.entity._on_remove = []

    async def request(self, mode):
        data = {"entity_id": [VIRTUAL]}
        if mode == HVACMode.OFF:
            name, handler = "turn_off", "async_turn_off"
        else:
            name, handler = "set_hvac_mode", "async_handle_set_hvac_mode_service"
            data["hvac_mode"] = mode
        call = ServiceCall(self.hass, "climate", name, data)
        async with asyncio.timeout(2):
            await service.entity_service_call(
                self.hass, {VIRTUAL: self.entity}, handler, call
            )
            await self.flush()

    async def test_manual_boiler_off_does_not_restart_heating(self):
        self.change(HEAT, "heat")
        self.change(ROOM, "19")
        await self.boot()
        self.change(HEAT, "off", context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_contextless_remote_off_while_cooling(self):
        self.change(AC, "cool")
        self.change(ROOM, "28")
        await self.boot(power_off_when_cooling_idle=True)
        self.change(AC, "off")
        await self.flush()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_off_supersedes_delayed_native_power_on(self):
        self.change(AC, supported_features=self.features | 128 | 256)
        self.change(ROOM, "28")
        await self.boot()
        self.pause = (AC, "turn_on")
        start = asyncio.create_task(self.request(HVACMode.COOL))
        await asyncio.wait_for(self.entered.wait(), 1)
        stop = asyncio.create_task(self.request(HVACMode.OFF))
        await asyncio.sleep(0)
        self.resume.set()
        await asyncio.gather(start, stop)
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)
        self.assertEqual(self.calls.count((AC, "turn_on")), 1)

    async def test_sensor_loss_allows_ha_off_service(self):
        self.change(AC, "cool", current_temperature=22)
        self.change(ROOM, "26")
        await self.boot()
        self.assertEqual(self.hass.states.get(AC).attributes["temperature"], 21.5)
        self.change(ROOM, "unavailable")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).attributes["temperature"], 24)
        await self.request(HVACMode.OFF)
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_offline_source_does_not_cancel_auto(self):
        self.change(AC, "cool")
        self.change(ROOM, "23")
        await self.boot()
        await self.request(HVACMode.HEAT_COOL)
        for state in ("unavailable", "unknown", "off"):
            self.change(HEAT, state)
            await self.flush()
            self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)

    async def test_stop_old_source_if_next_source_has_no_reading(self):
        self.change(AC, "cool", current_temperature=22)
        self.change(ROOM, "27")
        self.change(HEAT, current_temperature=None)
        await self.boot()
        await self.request(HVACMode.HEAT_COOL)
        self.calls.clear()
        self.change(ROOM, "20")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertNotIn((HEAT, 22.0), self.calls)
        self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
        self.change(HEAT, current_temperature=19)
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")

    async def test_pending_off_only_retries_failed_device(self):
        self.change(AC, "cool")
        await self.boot()
        self.unresponsive.add(AC)
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.OFF)
        self.unresponsive.clear()
        self.calls.clear()
        await self.entity._async_retry_turn_off()
        await self.flush()
        self.assertEqual(self.calls, [(AC, "off")])

    async def test_fourth_stale_activation_is_retried(self):
        self.change(HEAT, "heat")
        await self.boot()
        await self.request(HVACMode.OFF)
        own_context = self.contexts[self.calls.index((HEAT, "off"))]
        for _ in range(4):
            self.change(HEAT, "heat", context=own_context)
            await self.flush()
        self.assertIsNotNone(self.entity._source_off_retry_timer)
        await self.entity._async_retry_turn_off()
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "off")
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_unconfirmed_opposite_blocks_start_without_service_wait(self):
        self.change(AC, "unavailable", current_temperature=None)
        await self.boot()
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.HEAT)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entity.hvac_mode, HVACMode.OFF)

    async def test_offline_device_rechecked_on_recovery(self):
        self.change(AC, "unavailable")
        self.change(HEAT, "heat")
        self.change(ROOM, "19")
        await self.boot()
        with suppress(HomeAssistantError):
            await self.request(HVACMode.OFF)
        self.assertEqual(self.calls, [(HEAT, "off")])
        self.assertEqual(
            self.entity.extra_state_attributes["pending_off_sources"], [AC]
        )
        self.entity._off_guard_until = 0
        self.change(AC, "cool")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.calls.count((HEAT, "off")), 1)
        self.assertFalse(self.entity.extra_state_attributes["pending_off_sources"])

    async def test_cooling_lockout_stops_previous_heating(self):
        self.change(AC, "cool")
        self.change(ROOM, "23")
        await self.boot(power_off_when_cooling_idle=True)
        await self.request(HVACMode.HEAT_COOL)
        self.entity._cancel_idle_cooling_off_timer()
        await self.entity._async_power_off_idle_cooling()
        await self.flush()
        await self.entity.async_set_temperature(target_temp_low=24, target_temp_high=27)
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        await self.entity.async_set_temperature(target_temp_low=19, target_temp_high=22)
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "off")
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertFalse(self.entity.extra_state_attributes["heating_required"])
        self.assertIsNotNone(self.entity._cooling_restart_timer)

    async def test_explicit_cooling_does_not_bypass_restart_timer(self):
        self.change(AC, "cool")
        self.change(ROOM, "23")
        await self.boot(power_off_when_cooling_idle=True)
        self.entity._cancel_idle_cooling_off_timer()
        with patch("custom_components.better_climate.climate.time", return_value=100):
            await self.entity._async_power_off_idle_cooling()
            await self.flush()
        self.calls.clear()
        with patch("custom_components.better_climate.climate.time", return_value=110):
            await self.request(HVACMode.COOL)
        self.assertNotIn((AC, "cool"), self.calls)
        self.assertEqual(self.entity.hvac_mode, HVACMode.COOL)
        self.assertEqual(self.hass.states.get(AC).state, "off")

    async def test_primary_jump_needs_another_report(self):
        await self.boot(backup_temperature_sensor=SPARE, sensor_jump_limit=2)
        self.change(ROOM, "29")
        await self.flush()
        for _ in range(3):
            self.assertEqual(self.entity.native_current_temperature, 22)
            self.assertEqual(
                self.entity.extra_state_attributes["sensor_status"][ROOM], "unconfirmed"
            )
        self.change(ROOM, "29")
        await self.flush()
        self.assertEqual(self.entity.native_current_temperature, 29)
        self.assertEqual(self.entity.extra_state_attributes["sensor_used"], ROOM)

    async def test_stale_sensor_recovers_on_identical_report(self):
        from datetime import timedelta

        await self.boot(sensor_timeout_minutes=15)
        reported = self.hass.states.get(ROOM).last_reported
        with patch(
            "custom_components.better_climate.sensors.dt_util.utcnow",
            return_value=reported + timedelta(minutes=16),
        ):
            self.entity._cancel_sensor_timer()
            self.entity._update_sensor_timer()
            self.assertIsNone(self.entity.native_current_temperature)
            self.assertEqual(
                self.entity.extra_state_attributes["sensor_status"][ROOM], "stale"
            )
        self.change(ROOM, "24")
        await self.flush()
        self.assertEqual(self.entity.native_current_temperature, 24)
        self.assertIsNotNone(self.entity._sensor_timer)
        self.assertEqual(self.entity._sensor_signature, (ROOM, "ok", 24.0))

    async def test_sensor_priority_units_and_loss(self):
        self.change(SPARE, "77", unit_of_measurement="°F")
        self.change(AC, "cool", current_temperature=22)
        await self.boot(backup_temperature_sensor=SPARE)
        self.change(ROOM, "nan")
        await self.flush()
        self.assertEqual(self.entity.native_current_temperature, 25)
        self.assertEqual(self.entity.extra_state_attributes["sensor_used"], SPARE)
        self.change(SPARE, "77", unit_of_measurement="%")
        await self.flush()
        self.assertIsNone(self.entity.native_current_temperature)
        self.assertEqual(
            self.entity.extra_state_attributes["control_status"], "fallback"
        )
        self.change(ROOM, "27")
        await self.flush()
        self.assertEqual(self.entity.extra_state_attributes["sensor_used"], ROOM)
        self.assertEqual(
            self.entity.extra_state_attributes["control_status"], "cooling"
        )

    async def test_isolated_cooling_device_in_winter(self):
        self.change(AC, "unavailable")
        self.change(ROOM, "16")
        await self.boot(season="heat_only")
        self.assertEqual(self.entity.hvac_modes, ["off", "heat"])
        self.assertEqual((self.entity.min_temp, self.entity.max_temp), (5, 40))
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.COOL)
        await self.entity.async_turn_on()
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.assertFalse(any(src == AC for src, _ in self.calls))
        self.change(AC, "cool")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")

    async def test_active_excluded_heater_is_stopped_before_cooling(self):
        self.change(HEAT, "heat")
        self.change(ROOM, "27")
        await self.boot(season="cool_only")
        await self.request(HVACMode.COOL)
        self.assertEqual(self.calls[:2], [(HEAT, "off"), (AC, "cool")])
        self.assertEqual(self.entity.hvac_modes, ["off", "cool"])

    async def test_auto_waits_without_repeated_calls_then_recovers(self):
        self.change(AC, "unavailable")
        self.change(ROOM, "16")
        await self.boot()
        await self.request(HVACMode.HEAT_COOL)
        self.change(ROOM, "17")
        await self.flush()
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "opposite_unconfirmed"
        )
        self.change(AC, "off")
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.assertEqual(self.entity.hvac_mode, "heat_cool")
        self.assertIsNone(self.entity.extra_state_attributes["blocked_reason"])

    async def test_separate_heating_tuning_and_minimum_interval(self):
        self.change(HEAT, "heat", current_temperature=27)
        self.change(ROOM, "23")
        await self.boot(
            heating_hysteresis=1.5,
            heating_force_offset=1.5,
            heating_min_command_interval=300,
        )
        self.assertFalse(self.entity.extra_state_attributes["heating_required"])
        self.change(ROOM, "22.5")
        await self.flush()
        self.assertTrue(self.entity.extra_state_attributes["heating_required"])
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.entity._pending_timer)
        self.entity._last_command_at -= 301
        await self.entity._async_reconcile()
        await self.flush()
        self.assertEqual(self.calls, [(HEAT, 28.5)])

    async def test_auto_uses_the_two_distinct_thresholds(self):
        self.change(AC, "cool")
        self.change(ROOM, "21")
        await self.boot(heating_hysteresis=1.5)
        await self.request(HVACMode.HEAT_COOL)
        self.assertEqual(self.hass.states.get(AC).state, "cool")
        self.change(ROOM, "20.5")
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.change(ROOM, "25.5")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "cool")
        self.assertFalse(self.entity.extra_state_attributes["heating_required"])

    async def test_restores_unconfirmed_stop_after_restart(self):
        from homeassistant.core import State

        self.change(AC, "cool")
        restored = State(
            VIRTUAL,
            "off",
            {"temperature": 23, "pending_off_sources": [AC, "climate.deleted"]},
        )
        await self.boot(restored=restored)
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.entity.hvac_mode, "off")
        self.assertEqual(self.entity.native_target_temperature, 23)
        self.assertEqual(self.entity.extra_state_attributes["pending_off_sources"], [])

    async def test_manual_source_change_in_history_is_honored(self):
        self.change(AC, "cool", current_temperature=22)
        self.change(ROOM, "28")
        await self.boot()
        self.change(AC, temperature=26, context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature, 26)
        self.change(AC, current_temperature=23)
        await self.entity._async_reconcile(force=True)
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).attributes["temperature"], 22.5)
        self.change(AC, temperature=21.5, context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature, 21.5)

    async def test_manual_off_cancels_timer_and_survives_more_readings(self):
        self.change(AC, "cool")
        await self.boot(power_off_when_cooling_idle=True)
        self.assertIsNotNone(self.entity._idle_cooling_off_timer)
        self.change(AC, "off")
        self.change(ROOM, "30")
        await self.flush()
        self.assertIsNone(self.entity._idle_cooling_off_timer)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entity.hvac_mode, "off")

    async def test_entity_removal_cancels_jobs_and_listeners(self):
        self.change(AC, "cool")
        await self.boot(sensor_timeout_minutes=10, power_off_when_cooling_idle=True)
        self.cleanup_entity()
        self.change(ROOM, "30")
        self.change(HEAT, "heat")
        await self.flush()
        self.assertIsNone(self.entity._sensor_timer)
        self.assertIsNone(self.entity._idle_cooling_off_timer)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.entity._tasks)

    async def test_no_setpoint_before_mode_confirmation(self):
        self.change(ROOM, "27")
        self.change(AC, current_temperature=22)
        await self.boot()
        self.no_ack.add((AC, "cool"))
        start = asyncio.create_task(self.entity.async_set_hvac_mode(HVACMode.COOL))
        await asyncio.wait_for(self.entered.wait(), 1)
        await asyncio.sleep(0)
        self.assertEqual(self.calls, [(AC, "cool")])
        self.change(AC, "cool")
        await asyncio.wait_for(start, 1)
        await self.flush()
        self.assertEqual(self.calls, [(AC, "cool"), (AC, 21.5)])
        self.assertEqual(
            self.entity.extra_state_attributes["last_command_service"],
            "set_temperature",
        )
        self.assertEqual(
            self.entity.extra_state_attributes["last_command_result"], "sent"
        )

    async def test_off_interrupts_missing_mode_ack(self):
        await self.boot()
        self.no_ack.add((AC, "cool"))
        start = asyncio.create_task(self.entity.async_set_hvac_mode(HVACMode.COOL))
        await asyncio.wait_for(self.entered.wait(), 1)
        await asyncio.sleep(0)
        await asyncio.wait_for(self.entity.async_turn_off(), 1)
        await asyncio.wait_for(start, 1)
        late = self.contexts[0]
        self.entity._off_guard_until = 0
        self.change(AC, "cool", context=late)
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.entity.hvac_mode, "off")
        self.assertFalse(self.entity._commands._waiting)

    async def test_timeout_blocks_opposite_and_explains_failure(self):
        self.change(AC, "cool")
        await self.boot()
        self.no_ack.add((AC, "off"))
        with (
            patch(
                "custom_components.better_climate.commands.SOURCE_STATE_TIMEOUT", 0.02
            ),
            self.assertRaises(HomeAssistantError),
        ):
            await self.request(HVACMode.HEAT)
        await self.flush()
        self.assertEqual(self.calls, [(AC, "off")])
        self.assertEqual(
            self.entity.extra_state_attributes["last_command_result"], "timeout"
        )
        self.assertEqual(
            self.entity.extra_state_attributes["command_failures"], {AC: "timeout"}
        )
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "command_failed"
        )
        self.assertFalse(self.entity._commands._waiting)

    async def test_failed_switch_does_not_restart_old_source(self):
        self.change(AC, "cool")
        await self.boot()
        self.unresponsive.add(HEAT)
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.HEAT)
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.hass.states.get(HEAT).state, "off")
        self.assertEqual(self.entity.hvac_mode, "off")
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "command_failed"
        )

    async def test_direct_start_rejects_blind_operation(self):
        await self.boot()
        self.change(ROOM, "unavailable")
        await self.flush()
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.COOL)
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "room_sensor_missing"
        )
        self.change(ROOM, "27")
        await self.flush()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entity.extra_state_attributes["control_status"], "off")

    async def test_recovery_does_not_steal_a_running_mode(self):
        self.change(HEAT, "heat")
        self.change(ROOM, "20")
        await self.boot()
        self.change(AC, "unavailable")
        await self.flush()
        self.change(AC, "cool")
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertNotIn((HEAT, "off"), self.calls)

    async def test_user_on_after_guard_and_explicit_off_while_waiting(self):
        self.change(HEAT, "heat")
        await self.boot()
        await self.request(HVACMode.OFF)
        self.change(AC, "cool", context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.hvac_mode, "cool")
        self.assertFalse(self.entity.extra_state_attributes["pending_off_sources"])

    async def test_auto_failure_is_retried_and_cleared(self):
        self.change(ROOM, "27")
        self.change(AC, "cool")
        await self.boot()
        await self.request(HVACMode.HEAT_COOL)
        self.unresponsive.add(HEAT)
        self.change(ROOM, "18")
        await self.flush()
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "command_failed"
        )
        self.assertIsNotNone(self.entity._pending_timer)
        self.assertEqual(self.hass.states.get(AC).state, "off")
        self.assertEqual(self.calls.count((HEAT, "heat")), 1)
        self.unresponsive.clear()
        self.entity._cancel_pending_timer()
        await self.entity._async_reconcile(force=True)
        await self.flush()
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.assertFalse(self.entity.extra_state_attributes["command_failures"])
        self.assertIsNone(self.entity.extra_state_attributes["blocked_reason"])

    async def test_conflicting_user_request_cannot_cancel_an_offline_stop(self):
        self.change(AC, "unavailable")
        self.change(HEAT, "heat")
        await self.boot()
        self.pause = (HEAT, "off")
        stopping = asyncio.create_task(self.entity.async_turn_off())
        await asyncio.wait_for(self.entered.wait(), 1)
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_set_hvac_mode(HVACMode.COOL)
        self.resume.set()
        await asyncio.wait_for(stopping, 1)
        await self.flush()
        self.assertEqual(
            self.entity.extra_state_attributes["pending_off_sources"], [AC]
        )
        self.assertEqual(self.entity.hvac_mode, "off")

    async def test_restore_temperature_units_and_normalize_a_corrupt_range(self):
        from homeassistant.core import State

        restored = State(
            VIRTUAL,
            "off",
            {
                "temperature_unit": "°F",
                "temperature": 77,
                "target_temp_low": 82.4,
                "target_temp_high": 68,
            },
        )
        await self.boot(restored=restored)
        self.assertEqual(self.entity.native_target_temperature, 25)
        self.assertLess(
            self.entity.native_target_temperature_low,
            self.entity.native_target_temperature_high,
        )
        self.assertEqual(self.calls, [])

    async def test_equal_or_coupled_bounds_are_rejected_before_mutation(self):
        await self.boot()
        for low, high in ((24, 24), (26, 22), (23.9, 24.1), (float("inf"), 25)):
            with (
                self.subTest(low=low, high=high),
                self.assertRaises(HomeAssistantError),
            ):
                await self.entity.async_set_temperature(
                    target_temp_low=low, target_temp_high=high
                )
            self.assertEqual(self.entity.native_target_temperature_low, 22)
            self.assertEqual(self.entity.native_target_temperature_high, 25)
        self.assertEqual(self.calls, [])

    async def test_fahrenheit_system_uses_converted_defaults_and_observations(self):
        from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

        self.hass.config.units = US_CUSTOMARY_SYSTEM
        self.change(
            AC,
            current_temperature=75,
            temperature=75,
            min_temp=60,
            max_temp=86,
            target_temp_step=1,
        )
        self.change(
            HEAT,
            current_temperature=74,
            temperature=75,
            min_temp=42,
            max_temp=95,
            target_temp_step=1,
        )
        self.change(ROOM, "20")
        await self.boot()
        self.assertEqual(self.entity.native_current_temperature, 68)
        self.assertEqual(self.entity.native_target_temperature_low, 72)
        self.assertEqual(self.entity.native_target_temperature_high, 77)
        await self.request(HVACMode.HEAT_COOL)
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")
        self.assertEqual(self.hass.states.get(HEAT).attributes["temperature"], 75)

    async def test_dual_active_stop_failure_rechecked_before_any_setpoint(self):
        self.change(AC, "cool")
        self.change(HEAT, "heat")
        self.change(ROOM, "28")
        self.unresponsive.add(HEAT)
        await self.boot()
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "command_failed"
        )
        self.assertIsNotNone(self.entity._pending_timer)
        self.change(AC, current_temperature=22)
        self.change(HEAT, current_temperature=22)
        await self.flush()
        self.assertEqual(self.calls, [])
        self.unresponsive.clear()
        self.entity._cancel_pending_timer()
        await self.entity._async_reconcile()
        await self.flush()
        self.assertEqual(self.calls[0], (HEAT, "off"))
        self.assertEqual(self.hass.states.get(HEAT).state, "off")
        self.assertEqual(self.hass.states.get(AC).state, "cool")

    async def test_rapid_sensor_reports_do_not_queue_a_task_per_sample(self):
        await self.boot()
        await self.entity._control_lock.acquire()
        try:
            for i in range(250):
                self.change(ROOM, str(20 + i / 50))
            await asyncio.sleep(0)
            self.assertLessEqual(len(self.entity._tasks), 2)
        finally:
            self.entity._control_lock.release()
        await self.flush()
        self.assertAlmostEqual(self.entity.native_current_temperature, 24.98)
        self.assertEqual(self.calls, [])

    async def test_isolated_offline_equipment_does_not_stay_pending(self):
        self.change(AC, "unavailable")
        self.change(HEAT, "heat")
        await self.boot(season="heat_only")
        await self.request(HVACMode.OFF)
        self.assertEqual(self.calls, [(HEAT, "off")])
        self.assertEqual(self.entity.extra_state_attributes["control_status"], "off")
        self.assertEqual(self.entity.extra_state_attributes["pending_off_sources"], [])
        self.change(AC, "cool")
        await self.flush()
        self.assertEqual(self.hass.states.get(AC).state, "off")

    async def test_stale_timer_works_without_source_events(self):
        from datetime import timedelta

        self.change(AC, "cool", current_temperature=22)
        self.change(ROOM, "27")
        timers = []

        def scheduled(_hass, delay, action):
            timers.append((delay, action))
            return lambda: None

        with patch(
            "custom_components.better_climate.climate.async_call_later",
            side_effect=scheduled,
        ):
            await self.boot(sensor_timeout_minutes=5)
            expiry = next(callback for delay, callback in timers if delay > 299)
            self.assertEqual(self.hass.states.get(AC).attributes["temperature"], 21.5)
            reported = self.hass.states.get(ROOM).last_reported
            with patch(
                "custom_components.better_climate.sensors.dt_util.utcnow",
                return_value=reported + timedelta(minutes=6),
            ):
                expiry(None)
                await self.flush()
                self.assertEqual(
                    self.entity.extra_state_attributes["control_status"], "fallback"
                )
                self.assertEqual(self.calls, [(AC, 24)])
            self.change(ROOM, "27")
            await self.flush()
            self.assertEqual(
                self.entity.extra_state_attributes["control_status"], "cooling"
            )

    async def test_sensor_failure_during_start_avoids_forced_temperature(self):
        self.change(AC, current_temperature=21)
        self.change(ROOM, "28")
        await self.boot()
        self.no_ack.add((AC, "cool"))
        start = asyncio.create_task(self.entity.async_set_hvac_mode(HVACMode.HEAT_COOL))
        await asyncio.wait_for(self.entered.wait(), 1)
        self.change(ROOM, "unavailable")
        self.change(AC, "cool")
        await asyncio.wait_for(start, 1)
        await self.flush()
        self.assertNotIn((AC, 20.5), self.calls)
        self.assertEqual(self.hass.states.get(AC).attributes["temperature"], 25)

    async def test_invalid_manual_parameters_keep_previous_target(self):
        await self.boot(heating_entity=None)
        for params in (
            {"hvac_mode": "dry", "temperature": 20},
            {"hvac_mode": "no_such_mode"},
            {"target_temp_high": 24, "target_temp_low": 22},
            {"temperature": "not a number"},
            {"temperature": float("nan")},
        ):
            with self.subTest(params=params), self.assertRaises(HomeAssistantError):
                await self.entity.async_set_temperature(**params)
        self.assertEqual(self.entity.native_target_temperature, 24)
        self.assertEqual(self.calls, [])

    async def test_manual_source_targets_in_auto_preserve_a_real_band(self):
        self.change(ROOM, "28")
        await self.boot()
        await self.request(HVACMode.HEAT_COOL)
        self.change(AC, temperature=26, context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature_high, 26)
        self.change(HEAT, temperature=21, context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature_low, 21)
        self.change(HEAT, temperature=27, context=Context(user_id="user"))
        self.change(AC, temperature=21, context=Context(user_id="user"))
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature_low, 21)
        self.assertEqual(self.entity.native_target_temperature_high, 26)

    async def test_start_when_source_has_no_internal_temperature(self):
        self.change(AC, current_temperature=None)
        await self.boot()
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.COOL)
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"],
            "source_temperature_missing",
        )
        self.change(AC, current_temperature=23)
        await self.flush()
        self.assertEqual(self.entity.extra_state_attributes["control_status"], "off")
        self.assertEqual(self.calls, [])

    async def test_failed_temperature_command_does_not_mask_manual_target(self):
        self.change(AC, "cool", current_temperature=22)
        self.change(ROOM, "24")
        await self.boot()
        self.unresponsive.add(AC)
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_set_temperature(temperature=23)
        self.assertEqual(
            self.entity.extra_state_attributes["command_failures"], {AC: "failed"}
        )
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "command_failed"
        )
        self.unresponsive.clear()
        self.change(AC, temperature=21.5)
        await self.flush()
        self.assertEqual(self.entity.native_target_temperature, 21.5)

    async def test_idle_timer_and_restart_timer_recheck_demand(self):
        self.change(AC, "cool")
        self.change(ROOM, "23")
        callbacks = {}

        def schedule(_hass, delay, action):
            callbacks[round(delay)] = action
            return lambda: None

        with (
            patch(
                "custom_components.better_climate.climate.async_call_later",
                side_effect=schedule,
            ),
            patch(
                "custom_components.better_climate.climate.time", return_value=100
            ) as now,
        ):
            await self.boot(power_off_when_cooling_idle=True)
            callbacks[300](None)
            await self.flush()
            self.assertEqual(self.hass.states.get(AC).state, "off")
            now.return_value = 200
            self.change(ROOM, "28")
            await self.flush()
            self.assertEqual(
                self.entity.extra_state_attributes["control_status"],
                "waiting_for_restart",
            )
            self.assertNotIn((AC, "cool"), self.calls)
            now.return_value = 700
            callbacks[500](None)
            await self.flush()
            self.assertEqual(self.calls.count((AC, "cool")), 1)
            self.assertEqual(self.hass.states.get(AC).state, "cool")
            self.assertIsNone(self.entity.extra_state_attributes["cooling_restart_at"])

    async def test_turn_on_recalls_automatic_mode_after_explicit_stop(self):
        await self.boot()
        await self.entity.async_set_temperature(
            hvac_mode="heat_cool", target_temp_low=20, target_temp_high=26
        )
        await self.flush()
        await self.request(HVACMode.OFF)
        self.change(ROOM, "18")
        await self.entity.async_turn_on()
        await self.flush()
        self.assertEqual(self.entity.hvac_mode, "heat_cool")
        self.assertEqual(self.entity.native_target_temperature_low, 20)
        self.assertEqual(self.entity.native_target_temperature_high, 26)
        self.assertEqual(self.hass.states.get(HEAT).state, "heat")

    async def test_rejected_start_after_off_clears_warning_without_restart(self):
        self.change(AC, "cool")
        await self.boot()
        await self.request(HVACMode.OFF)
        self.calls.clear()
        self.change(HEAT, "unavailable")
        await self.flush()
        with self.assertRaises(HomeAssistantError):
            await self.request(HVACMode.COOL)
        self.assertEqual(
            self.entity.extra_state_attributes["blocked_reason"], "opposite_unconfirmed"
        )
        self.change(HEAT, "off")
        await self.flush()
        self.assertEqual(self.entity.extra_state_attributes["control_status"], "off")
        self.assertEqual(self.calls, [])
