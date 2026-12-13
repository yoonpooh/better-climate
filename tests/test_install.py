"""Load the custom integration with real HA config entries, services and storage."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from homeassistant import bootstrap, config_entries, data_entry_flow, loader
from homeassistant.components.climate import DATA_COMPONENT, ClimateEntity
from homeassistant.components.climate.const import ClimateEntityFeature, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.better_climate.const import DOMAIN
from custom_components.better_climate.diagnostics import (
    async_get_config_entry_diagnostics,
)

if hasattr(data_entry_flow, "probatio"):
    from probatio import to_field_list as serialize
else:
    from voluptuous_serialize import convert as serialize

COMPONENTS = Path(__file__).resolve().parents[1] / "custom_components"
BASE = {
    "name": "Test room",
    "cooling_entity": "climate.air",
    "temperature_sensor": "sensor.room",
}


class TestAppliance(ClimateEntity):
    """An in-memory climate device behind HA's actual climate services."""

    __test__ = False
    _attr_should_poll = False
    _attr_hvac_mode = HVACMode.OFF
    _attr_min_temp = 16
    _attr_max_temp = 30
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )
    if hasattr(ClimateEntity, "native_temperature_unit"):
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        _attr_native_current_temperature = 24
        _attr_native_target_temperature = 24
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS
        _attr_current_temperature = 24
        _attr_target_temperature = 24

    def __init__(self, entity_id, mode, trace):
        self.entity_id = entity_id
        self._attr_name = entity_id.split(".")[1]
        self._attr_hvac_modes = [HVACMode.OFF, mode]
        self.trace = trace

    async def async_set_hvac_mode(self, hvac_mode):
        self.trace.append((self.entity_id, hvac_mode))
        self._attr_hvac_mode = hvac_mode
        self.async_write_ha_state()

    async def async_turn_on(self):
        await self.async_set_hvac_mode(self._attr_hvac_modes[1])

    async def async_turn_off(self):
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs):
        value = kwargs["temperature"]
        self.trace.append((self.entity_id, value))
        if hasattr(ClimateEntity, "native_temperature_unit"):
            self._attr_native_target_temperature = value
        else:
            self._attr_target_temperature = value
        self.async_write_ha_state()


class IntegrationInstallTest(unittest.IsolatedAsyncioTestCase):
    """Exercise the same form and entity platform paths used by the HA UI."""

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        (Path(folder.name) / "custom_components").symlink_to(
            COMPONENTS, target_is_directory=True
        )
        self.hass = hass = HomeAssistant(folder.name)
        self.addAsyncCleanup(hass.async_stop)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        self.assertTrue(await bootstrap.async_load_base_functionality(hass))
        self.assertTrue(await async_setup_component(hass, "climate", {}))
        self.flow = hass.config_entries.flow
        for entity_id, mode in [
            ("climate.air", "cool"),
            ("climate.boiler", "heat"),
            ("climate.replacement", "cool"),
        ]:
            hass.states.async_set(
                entity_id,
                "off",
                {
                    "supported_features": 1,
                    "hvac_modes": ["off", mode],
                    "min_temp": 16,
                    "max_temp": 30,
                    "target_temp_step": 0.5,
                    "current_temperature": 23,
                    "temperature": 24,
                },
            )
        for entity_id in ("sensor.room", "sensor.backup"):
            hass.states.async_set(
                entity_id,
                "23",
                {"unit_of_measurement": "°C", "device_class": "temperature"},
            )

    async def start_flow(self, entry=None):
        context = (
            {"source": "user"}
            if entry is None
            else {"source": "reconfigure", "entry_id": entry.entry_id}
        )
        form = await self.flow.async_init(DOMAIN, context=context)
        self.assertEqual(form["type"], "form")
        fields = serialize(form["data_schema"], custom_serializer=cv.custom_serializer)
        return form["flow_id"], {field["name"]: field for field in fields}

    async def submit(self, flow_id, **options):
        async with asyncio.timeout(10):
            result = await self.flow.async_configure(
                flow_id, user_input={**BASE, **options}
            )
            await self.hass.async_block_till_done()
            return result

    def virtual(self, entry):
        return er.async_get(self.hass).async_get_entity_id(
            "climate", DOMAIN, entry.entry_id
        )

    async def test_configure_replace_and_remove_optional_devices(self):
        flow_id, fields = await self.start_flow()
        for filename in (
            "strings.json",
            "translations/en.json",
            "translations/ko.json",
        ):
            texts = json.loads((COMPONENTS / DOMAIN / filename).read_text())
            for step in ("user", "reconfigure"):
                content = texts["config"]["step"][step]
                self.assertEqual(
                    set(content["data"]) | set(content["sections"]), set(fields)
                )
                for key, group in content["sections"].items():
                    self.assertEqual(
                        set(group["data"]),
                        {field["name"] for field in fields[key]["schema"]},
                    )
            self.assertEqual(
                set(texts["selector"]["season"]["options"]),
                {"both", "cool_only", "heat_only"},
            )

        result = await self.submit(
            flow_id,
            heating_entity="climate.boiler",
            backup_temperature_sensor="sensor.backup",
            heating={"heating_hysteresis": 1.2},
            sensors={"sensor_timeout_minutes": 30},
        )
        self.assertEqual(result["type"], "create_entry")
        entry = result["result"]
        self.assertEqual(entry.version, 2)
        self.assertEqual(entry.data["heating_hysteresis"], 1.2)
        self.assertEqual(entry.data["sensor_timeout_minutes"], 30)
        virtual = self.virtual(entry)
        self.assertEqual(self.hass.states.get(virtual).state, "off")
        report = await async_get_config_entry_diagnostics(self.hass, entry)
        self.assertEqual(report["controller"]["sensor_used"], "primary")
        self.assertEqual(
            report["controller"]["sensor_status"], {"primary": "ok", "backup": "ok"}
        )
        self.assertEqual(report["devices"]["heating"]["state"], "off")
        for private in (
            entry.entry_id,
            entry.title,
            virtual,
            "climate.air",
            "climate.boiler",
            "sensor.room",
            "sensor.backup",
        ):
            self.assertNotIn(private, json.dumps(report))
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": virtual, "temperature": 22.5},
            blocking=True,
        )
        flow_id, fields = await self.start_flow(entry)
        self.assertIn(
            virtual, fields["heating_entity"]["selector"]["entity"]["exclude_entities"]
        )
        self.assertNotIn("default", fields["heating_entity"])
        result = await self.submit(
            flow_id, name="New room", cooling_entity="climate.replacement"
        )
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(entry.unique_id, "climate.replacement")
        for key in (
            "heating_entity",
            "backup_temperature_sensor",
            "heating_hysteresis",
        ):
            self.assertNotIn(key, entry.data)
        self.assertEqual(self.virtual(entry), virtual)
        self.assertEqual(self.hass.states.get(virtual).attributes["temperature"], 22.5)
        self.assertEqual(
            self.hass.states.get(virtual).attributes["hvac_modes"], ["off", "cool"]
        )
        self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))

    async def test_edit_offline_room_and_protect_existing_entry(self):
        first, _ = await self.start_flow()
        entry = (await self.submit(first, heating_entity="climate.boiler"))["result"]
        second, _ = await self.start_flow()
        other = (
            await self.submit(
                second, name="Other", cooling_entity="climate.replacement"
            )
        )["result"]
        edit, _ = await self.start_flow(entry)
        duplicate = await self.submit(edit, cooling_entity="climate.replacement")
        self.assertEqual(duplicate["reason"], "already_configured")
        self.assertEqual(entry.unique_id, "climate.air")
        self.assertNotEqual(self.virtual(entry), self.virtual(other))
        self.hass.states.async_set("climate.air", "unavailable")
        await self.hass.async_block_till_done()
        edit, _ = await self.start_flow(entry)
        result = await self.submit(
            edit, heating_entity="climate.boiler", season="heat_only"
        )
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(
            self.hass.states.get(self.virtual(entry)).attributes["hvac_modes"],
            ["off", "heat"],
        )
        for room in (entry, other):
            self.assertTrue(await self.hass.config_entries.async_unload(room.entry_id))

    async def test_real_climate_service_round_trip(self):
        trace = []
        ac, boiler = "climate.lab_air", "climate.lab_boiler"
        hass = self.hass
        await hass.data[DATA_COMPONENT].async_add_entities(
            [
                TestAppliance(ac, HVACMode.COOL, trace),
                TestAppliance(boiler, HVACMode.HEAT, trace),
            ]
        )
        flow, _ = await self.start_flow()
        result = await self.submit(
            flow,
            cooling_entity=ac,
            heating_entity=boiler,
            backup_temperature_sensor="sensor.backup",
        )
        entry = result["result"]
        entity_id = self.virtual(entry)

        async def call(action, **data):
            async with asyncio.timeout(3):
                await hass.services.async_call(
                    "climate", action, {"entity_id": entity_id, **data}, blocking=True
                )
                await hass.async_block_till_done()

        hass.states.async_set("sensor.room", "27", {"unit_of_measurement": "°C"})
        await call("set_hvac_mode", hvac_mode="heat_cool")
        self.assertEqual(hass.states.get(ac).state, "cool")
        self.assertEqual(hass.states.get(ac).attributes["temperature"], 23.5)
        self.assertEqual(hass.states.get(entity_id).attributes["target_temp_high"], 25)
        trace.clear()
        hass.states.async_set("sensor.room", "18", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        self.assertEqual(trace[:2], [(ac, "off"), (boiler, "heat")])
        self.assertEqual(hass.states.get(boiler).attributes["temperature"], 24.5)
        self.assertEqual(hass.states.get(entity_id).state, "heat_cool")
        hass.states.async_set("sensor.room", "unavailable")
        await hass.async_block_till_done()
        self.assertEqual(
            hass.states.get(entity_id).attributes["sensor_used"], "sensor.backup"
        )
        hass.states.async_set("sensor.backup", "unavailable")
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(boiler).attributes["temperature"], 22)
        self.assertEqual(
            hass.states.get(entity_id).attributes["control_status"], "fallback"
        )
        await call("turn_off")
        for source in (ac, boiler, entity_id):
            self.assertEqual(hass.states.get(source).state, "off")
        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
