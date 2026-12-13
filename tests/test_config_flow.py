"""Focused tests for Better Climate configuration validation."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

try:
    from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
    from homeassistant.const import ATTR_SUPPORTED_FEATURES
    from homeassistant.core import State
except ModuleNotFoundError as err:
    raise unittest.SkipTest("Home Assistant is not installed") from err

from custom_components.better_climate.config_flow import BetterClimateConfigFlow
from custom_components.better_climate.const import (
    CONF_COOLING_ENTITY,
    CONF_FAN,
    CONF_FORCE_OFFSET,
    CONF_HYSTERESIS,
    CONF_MIN_COMMAND_INTERVAL,
    CONF_POWER_OFF_WHEN_COOLING_IDLE,
    CONF_TEMPERATURE_SENSOR,
)

COOLING = "climate.cooling"
SENSOR = "sensor.room_temperature"
FAN = "fan.ceiling"


class ConfigFlowValidationTest(unittest.TestCase):
    """Verify the optional fan capability boundary."""

    def test_generic_fan_does_not_require_direction_control(self) -> None:
        states = {
            COOLING: State(
                COOLING,
                HVACMode.OFF,
                {
                    "hvac_modes": [HVACMode.OFF, HVACMode.COOL],
                    "current_temperature": 24,
                    ATTR_SUPPORTED_FEATURES: int(
                        ClimateEntityFeature.TARGET_TEMPERATURE
                    ),
                },
            ),
            SENSOR: State(SENSOR, "24"),
            FAN: State(FAN, "off"),
        }
        flow = SimpleNamespace(
            hass=SimpleNamespace(
                states=SimpleNamespace(get=states.get),
                config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
            )
        )
        data = {
            CONF_COOLING_ENTITY: COOLING,
            CONF_TEMPERATURE_SENSOR: SENSOR,
            CONF_FAN: FAN,
        }

        self.assertEqual(BetterClimateConfigFlow._validate(flow, data), {})

    def test_climate_source_requires_off_and_target_temperature(self) -> None:
        states = {
            COOLING: State(
                COOLING,
                HVACMode.COOL,
                {
                    "hvac_modes": [HVACMode.COOL],
                    "current_temperature": 24,
                    ATTR_SUPPORTED_FEATURES: int(
                        ClimateEntityFeature.TARGET_TEMPERATURE
                    ),
                },
            ),
            SENSOR: State(SENSOR, "24"),
        }
        flow = SimpleNamespace(
            hass=SimpleNamespace(
                states=SimpleNamespace(get=states.get),
                config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
            )
        )
        data = {
            CONF_COOLING_ENTITY: COOLING,
            CONF_TEMPERATURE_SENSOR: SENSOR,
        }

        self.assertEqual(
            BetterClimateConfigFlow._validate(flow, data)[CONF_COOLING_ENTITY],
            "off_not_supported",
        )

        states[COOLING] = State(
            COOLING,
            HVACMode.OFF,
            {
                "hvac_modes": [HVACMode.OFF, HVACMode.COOL],
                "current_temperature": 24,
                ATTR_SUPPORTED_FEATURES: 0,
            },
        )
        self.assertEqual(
            BetterClimateConfigFlow._validate(flow, data)[CONF_COOLING_ENTITY],
            "target_temperature_not_supported",
        )


class ConfigFlowReconfigureTest(unittest.IsolatedAsyncioTestCase):
    """Verify an existing configuration can be replaced and reloaded."""

    async def test_reconfigure_updates_entry_data_and_reloads(self) -> None:
        entry = SimpleNamespace(
            entry_id="test",
            data={"name": "Old", CONF_COOLING_ENTITY: "climate.replaced"},
        )
        updated = {
            "name": "Living room",
            CONF_COOLING_ENTITY: COOLING,
            CONF_TEMPERATURE_SENSOR: SENSOR,
            CONF_FAN: FAN,
            CONF_HYSTERESIS: 0.3,
            CONF_FORCE_OFFSET: 0.5,
            CONF_MIN_COMMAND_INTERVAL: 10,
            CONF_POWER_OFF_WHEN_COOLING_IDLE: True,
        }
        result = {"type": "abort", "reason": "reconfigure_successful"}
        flow = SimpleNamespace(
            _get_reconfigure_entry=Mock(return_value=entry),
            _validate=Mock(return_value={}),
            async_set_unique_id=AsyncMock(return_value=None),
            async_update_reload_and_abort=Mock(return_value=result),
        )

        self.assertEqual(
            await BetterClimateConfigFlow.async_step_reconfigure(flow, updated),
            result,
        )
        flow.async_set_unique_id.assert_awaited_once_with(COOLING)
        flow._validate.assert_called_once_with(updated, entry.data)
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry,
            unique_id=COOLING,
            title="Living room",
            data=updated,
        )


class RoomFormTest(unittest.TestCase):
    """Validate device pairs, replacements and advanced settings."""

    def setUp(self):
        self.data = {
            "name": "Room",
            CONF_COOLING_ENTITY: COOLING,
            CONF_TEMPERATURE_SENSOR: SENSOR,
        }
        self.attrs = {
            "hvac_modes": ["off", "cool", "heat"],
            "supported_features": 1,
            "current_temperature": 22,
            "min_temp": 18,
            "max_temp": 30,
            "target_temp_step": 1,
        }
        self.states = {
            COOLING: State(COOLING, "off", self.attrs),
            SENSOR: State(SENSOR, "20"),
        }
        self.flow = BetterClimateConfigFlow()
        self.flow.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
        )

    def test_no_recursion_or_shared_cooling_and_heating_device(self):
        self.states["climate.virtual"] = State(
            "climate.virtual",
            "off",
            {**self.attrs, "cooling_source": COOLING, "temperature_sensor": SENSOR},
        )
        for source, reason in [
            (COOLING, "sources_must_differ"),
            ("climate.virtual", "virtual_source"),
            ("climate.deleted", "entity_not_found"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(
                    self.flow._validate({**self.data, "heating_entity": source}),
                    {"heating_entity": reason},
                )

    def test_common_range_fits_two_steps(self):
        data = {**self.data, "heating_entity": "climate.boiler"}
        for minimum in (30, 29.5, 31, float("nan")):
            with self.subTest(minimum=minimum):
                self.states["climate.boiler"] = State(
                    "climate.boiler",
                    "off",
                    {**self.attrs, "min_temp": minimum, "max_temp": 40},
                )
                self.assertEqual(
                    self.flow._validate(data),
                    {"heating_entity": "temperature_ranges_do_not_overlap"},
                )
        self.states["climate.boiler"] = State(
            "climate.boiler", "off", {**self.attrs, "min_temp": 29, "max_temp": 40}
        )
        self.assertEqual(self.flow._validate(data), {})

    def test_sensor_and_season_error_messages(self):
        for key, value, error in [
            ("backup_temperature_sensor", SENSOR, "sensors_must_differ"),
            (
                "backup_temperature_sensor",
                "sensor.missing",
                "temperature_not_available",
            ),
            ("fan", "fan.unknown", "entity_not_found"),
            ("season", "heat_only", "heating_required"),
            ("name", "  ", "name_required"),
        ]:
            with self.subTest(key=key, value=value):
                where = "heating_entity" if key == "season" else key
                self.assertEqual(
                    self.flow._validate({**self.data, key: value}), {where: error}
                )

    def test_offline_kept_and_new_devices_are_distinct(self):
        self.states[COOLING] = State(COOLING, "unavailable")
        self.states[SENSOR] = State(SENSOR, "unknown")
        self.assertEqual(self.flow._validate(self.data, self.data), {})
        self.assertEqual(
            self.flow._validate(self.data),
            {
                key: "temperature_not_available"
                for key in (CONF_COOLING_ENTITY, CONF_TEMPERATURE_SENSOR)
            },
        )

    def test_unsupported_and_damaged_source_metadata(self):
        for change, reason in [
            ({"hvac_modes": ["off", "heat"]}, "cool_not_supported"),
            ({"current_temperature": float("nan")}, "temperature_not_available"),
            ({"target_temp_step": 0}, "temperature_ranges_do_not_overlap"),
            ({"supported_features": None}, "target_temperature_not_supported"),
        ]:
            with self.subTest(change=change):
                self.states[COOLING] = State(COOLING, "off", {**self.attrs, **change})
                self.assertEqual(
                    self.flow._validate(self.data), {CONF_COOLING_ENTITY: reason}
                )
