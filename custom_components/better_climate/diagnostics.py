"""Downloadable diagnostics with role labels in place of household identifiers."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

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
    DOMAIN,
)

_ROLES = {
    CONF_COOLING_ENTITY: "cooling",
    CONF_HEATING_ENTITY: "heating",
    CONF_TEMPERATURE_SENSOR: "primary",
    CONF_BACKUP_SENSOR: "backup",
    CONF_FAN: "fan",
}
_SETTINGS = (
    CONF_HYSTERESIS,
    CONF_FORCE_OFFSET,
    CONF_MIN_COMMAND_INTERVAL,
    CONF_POWER_OFF_WHEN_COOLING_IDLE,
    CONF_SEASON,
    CONF_HEATING_HYSTERESIS,
    CONF_HEATING_FORCE_OFFSET,
    CONF_HEATING_INTERVAL,
    CONF_SENSOR_TIMEOUT,
    CONF_SENSOR_JUMP,
)
_CONTROLLER = (
    "control_status",
    "blocked_reason",
    "season",
    "cooling_required",
    "heating_required",
    "last_active_mode",
    "last_requested_mode",
    "idle_source_mode",
    "fan_owned",
    "fan_manual_off_mode",
    "off_retry_scheduled",
    "temperature_update_pending",
    "last_command_service",
    "last_command_result",
    "target_unit",
    "hvac_action",
    "current_temperature",
    "temperature",
    "target_temp_low",
    "target_temp_high",
    "command_temperature",
    "last_requested_temperature",
    "cooling_restart_at",
)
_CAPABILITIES = (
    "supported_features",
    "current_temperature",
    "min_temp",
    "max_temp",
    "target_temp_step",
    "temperature",
    "temperature_unit",
    "hvac_action",
    "unit_of_measurement",
    "percentage",
    "percentage_step",
    "direction",
)


def _snapshot(state: State | None, keys: tuple[str, ...]) -> dict[str, Any]:
    if state is None:
        return {"state": "missing"}
    # Do not include arbitrary attributes, raw configuration, names or contexts.
    return {
        "state": state.state,
        **{key: state.attributes[key] for key in keys if key in state.attributes},
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Export troubleshooting data using a fixed list of controller properties."""
    roles = {
        entry.data[key]: role for key, role in _ROLES.items() if entry.data.get(key)
    }
    virtual_id = er.async_get(hass).async_get_entity_id(
        "climate", DOMAIN, entry.entry_id
    )
    state = hass.states.get(virtual_id) if virtual_id else None
    controller = _snapshot(state, _CONTROLLER)
    if state is not None:
        attrs = state.attributes
        for key in ("sensor_used", "last_command_source"):
            controller[key] = roles.get(attrs.get(key))
        controller["pending_off_sources"] = [
            roles[source]
            for source in attrs.get("pending_off_sources", [])
            if source in roles
        ]
        for key in ("sensor_status", "command_failures"):
            controller[key] = {
                roles[source]: value
                for source, value in attrs.get(key, {}).items()
                if source in roles
            }
    return {
        "entry_version": entry.version,
        "temperature_unit": hass.config.units.temperature_unit,
        "settings": {key: entry.data[key] for key in _SETTINGS if key in entry.data},
        "controller": controller,
        "devices": {
            role: _snapshot(hass.states.get(entity_id), _CAPABILITIES)
            for entity_id, role in roles.items()
        },
    }
