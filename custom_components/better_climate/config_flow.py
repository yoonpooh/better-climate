"""Set up a room controller and edit it without replacing its HA entity."""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import Any

from homeassistant import config_entries, data_entry_flow
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_STEP,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.fan import DOMAIN as FAN_DOMAIN
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    CONF_NAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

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
    DEFAULT_POWER_OFF_WHEN_COOLING_IDLE,
    DOMAIN,
    SEASON_BOTH,
    SEASON_COOL,
    SEASON_HEAT,
)
from .sensors import sensor_value

# Use the same schema library as HA, even if another integration installed both.
if hasattr(data_entry_flow, "probatio"):
    import probatio as vol
else:
    import voluptuous as vol  # type: ignore[no-redef]

_SECTIONS = ("control", "heating", "sensors")
_SOURCES = (CONF_COOLING_ENTITY, CONF_HEATING_ENTITY)


def _flatten(form: Mapping[str, Any]) -> dict[str, Any]:
    """Keep v2 entry data flat. A cleared optional field removes its override."""
    data = dict(form)
    for section in _SECTIONS:
        data.update(data.pop(section, {}) or {})
    data[CONF_NAME] = data[CONF_NAME].strip()
    return {
        key: value
        for key, value in data.items()
        if key == CONF_NAME or value not in (None, "")
    }


def _source_error(state: State | None, mode: HVACMode, retained: bool) -> str | None:
    """Let the user edit an existing room while its devices are offline."""
    if (
        state is not None
        and "cooling_source" in state.attributes
        and "temperature_sensor" in state.attributes
    ):
        return "virtual_source"
    if state is None:
        return None if retained else "entity_not_found"
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None if retained else "temperature_not_available"
    modes = state.attributes.get(ATTR_HVAC_MODES) or []
    if mode not in modes:
        return "cool_not_supported" if mode == HVACMode.COOL else "heat_not_supported"
    if HVACMode.OFF not in modes:
        return "off_not_supported"
    features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
    if (
        not isinstance(features, int)
        or not features & ClimateEntityFeature.TARGET_TEMPERATURE
    ):
        return "target_temperature_not_supported"
    value = state.attributes.get("current_temperature")
    if not retained and (not isinstance(value, (int, float)) or not isfinite(value)):
        return "temperature_not_available"
    return None


def _valid_range(sources: list[State]) -> bool:
    """Require space for two distinct setpoints in a shared temperature range."""
    minimum, maximum, step = -float("inf"), float("inf"), 0.0
    for source in sources:
        if source.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            continue
        attrs = source.attributes
        for key in (ATTR_MIN_TEMP, ATTR_MAX_TEMP, ATTR_TARGET_TEMP_STEP):
            value = attrs.get(key)
            if value is not None and (
                not isinstance(value, (int, float)) or not isfinite(value)
            ):
                return False
        lower, upper = attrs.get(ATTR_MIN_TEMP), attrs.get(ATTR_MAX_TEMP)
        if lower is not None:
            minimum = max(minimum, lower)
        if upper is not None:
            maximum = min(maximum, upper)
        resolution = attrs.get(ATTR_TARGET_TEMP_STEP)
        if resolution is not None and resolution <= 0:
            return False
        step = max(step, resolution or 0.5)
    return maximum > minimum and maximum - minimum + 1e-6 >= step


def _number(low: float, high: float, step: float, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=low,
            max=high,
            step=step,
            unit_of_measurement=unit,
            mode=NumberSelectorMode.BOX,
        )
    )


class BetterClimateConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Better Climate config flow."""

    VERSION = 2

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Create a Better Climate entity."""
        errors = {}
        data = _flatten(user_input) if user_input is not None else {}
        if user_input is not None:
            errors = self._validate(data)
            if not errors:
                await self.async_set_unique_id(data[CONF_COOLING_ENTITY])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=data[CONF_NAME], data=data)
        return self.async_show_form(
            step_id="user", data_schema=self._schema(data), errors=errors
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Preserve the entry and virtual entity IDs when replacing an appliance."""
        entry = self._get_reconfigure_entry()
        errors = {}
        data = _flatten(user_input) if user_input is not None else dict(entry.data)
        if user_input is not None:
            errors = self._validate(data, entry.data)
            if not errors:
                cooling = data[CONF_COOLING_ENTITY]
                existing = await self.async_set_unique_id(cooling)
                if existing is not None and existing.entry_id != entry.entry_id:
                    return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=cooling,
                    title=data[CONF_NAME],
                    data=data,
                )
        return self.async_show_form(
            step_id="reconfigure", data_schema=self._schema(data), errors=errors
        )

    def _validate(
        self, data: dict[str, Any], previous: Mapping[str, Any] | None = None
    ) -> dict[str, str]:
        previous = previous or {}
        errors: dict[str, str] = {}
        if not data.get(CONF_NAME, "Better Climate").strip():
            errors[CONF_NAME] = "name_required"
        season = data.get(CONF_SEASON, SEASON_BOTH)
        if season == SEASON_HEAT and not data.get(CONF_HEATING_ENTITY):
            errors[CONF_HEATING_ENTITY] = "heating_required"
        sources = []
        for key, mode in (
            (CONF_COOLING_ENTITY, HVACMode.COOL),
            (CONF_HEATING_ENTITY, HVACMode.HEAT),
        ):
            entity_id = data.get(key)
            if not entity_id:
                continue
            source = self.hass.states.get(entity_id)
            error = _source_error(source, mode, entity_id == previous.get(key))
            if error:
                errors[key] = error
            elif source is not None and (
                season == SEASON_BOTH
                or (season == SEASON_COOL and mode == HVACMode.COOL)
                or (season == SEASON_HEAT and mode == HVACMode.HEAT)
            ):
                sources.append(source)
        if data[CONF_COOLING_ENTITY] == data.get(CONF_HEATING_ENTITY):
            errors[CONF_HEATING_ENTITY] = "sources_must_differ"
        if not any(key in errors for key in _SOURCES) and not _valid_range(sources):
            key = (
                CONF_HEATING_ENTITY
                if data.get(CONF_HEATING_ENTITY) and season != SEASON_COOL
                else CONF_COOLING_ENTITY
            )
            errors[key] = "temperature_ranges_do_not_overlap"

        for key in (CONF_TEMPERATURE_SENSOR, CONF_BACKUP_SENSOR):
            entity_id = data.get(key)
            if not entity_id or entity_id == previous.get(key):
                continue
            sensor = self.hass.states.get(entity_id)
            if sensor_value(sensor, self.hass.config.units.temperature_unit) is None:
                errors[key] = "temperature_not_available"
        if data.get(CONF_BACKUP_SENSOR) == data[CONF_TEMPERATURE_SENSOR]:
            errors[CONF_BACKUP_SENSOR] = "sensors_must_differ"

        fan = data.get(CONF_FAN)
        if fan and previous.get(CONF_FAN) != fan and self.hass.states.get(fan) is None:
            errors[CONF_FAN] = "entity_not_found"
        return errors

    def _schema(self, defaults: Mapping[str, Any]):
        # Suggestions prefill optional fields without injecting a deleted value.
        def optional(key: str):
            if key in defaults:
                return vol.Optional(key, description={"suggested_value": defaults[key]})
            return vol.Optional(key)

        def required(key: str):
            return (
                vol.Required(key, default=defaults[key])
                if key in defaults
                else vol.Required(key)
            )

        def setting(key: str, default: Any):
            return vol.Optional(key, default=defaults.get(key, default))

        def group(fields: dict):
            return data_entry_flow.section(vol.Schema(fields), {"collapsed": True})

        registry = er.async_get(self.hass)
        excluded = [
            entity.entity_id
            for entry in self._async_current_entries()
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        ]
        climate = EntitySelector(
            EntitySelectorConfig(domain=CLIMATE_DOMAIN, exclude_entities=excluded)
        )
        sensor = EntitySelector(
            EntitySelectorConfig(domain=SENSOR_DOMAIN, device_class="temperature")
        )
        unit = self.hass.config.units.temperature_unit
        return vol.Schema(
            {
                vol.Required(
                    CONF_NAME, default=defaults.get(CONF_NAME, "Better Climate")
                ): str,
                required(CONF_COOLING_ENTITY): climate,
                optional(CONF_HEATING_ENTITY): climate,
                required(CONF_TEMPERATURE_SENSOR): sensor,
                optional(CONF_BACKUP_SENSOR): sensor,
                optional(CONF_FAN): EntitySelector(
                    EntitySelectorConfig(domain=FAN_DOMAIN)
                ),
                setting(CONF_SEASON, SEASON_BOTH): SelectSelector(
                    SelectSelectorConfig(
                        options=[SEASON_BOTH, SEASON_COOL, SEASON_HEAT],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="season",
                    )
                ),
                setting(
                    CONF_POWER_OFF_WHEN_COOLING_IDLE,
                    DEFAULT_POWER_OFF_WHEN_COOLING_IDLE,
                ): bool,
                vol.Optional("control", default=dict): group(
                    {
                        setting(CONF_HYSTERESIS, DEFAULT_HYSTERESIS): _number(
                            0.1, 2, 0.1, unit
                        ),
                        setting(CONF_FORCE_OFFSET, DEFAULT_FORCE_OFFSET): _number(
                            0.5, 3, 0.5, unit
                        ),
                        setting(
                            CONF_MIN_COMMAND_INTERVAL, DEFAULT_MIN_COMMAND_INTERVAL
                        ): _number(10, 900, 10, "s"),
                    }
                ),
                vol.Optional("heating", default=dict): group(
                    {
                        optional(CONF_HEATING_HYSTERESIS): _number(0.1, 2, 0.1, unit),
                        optional(CONF_HEATING_FORCE_OFFSET): _number(0.5, 3, 0.5, unit),
                        optional(CONF_HEATING_INTERVAL): _number(10, 900, 10, "s"),
                    }
                ),
                vol.Optional("sensors", default=dict): group(
                    {
                        setting(CONF_SENSOR_TIMEOUT, 0): _number(0, 1440, 1, "min"),
                        setting(CONF_SENSOR_JUMP, 0): _number(0, 20, 0.5, unit),
                    }
                ),
            }
        )
