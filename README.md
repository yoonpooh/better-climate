# Better Climate

[한국어 안내](https://github.com/yoonpooh/better-climate/blob/main/README.ko.md) · [Releases](https://github.com/yoonpooh/better-climate/releases) · [Troubleshooting](#troubleshooting)

Control an air conditioner and an optional heater or boiler as **one Home Assistant thermostat**. Put a temperature sensor where you sit or sleep. Better Climate adjusts each appliance's own setpoint to reach the room target. An optional fan follows the selected mode.

For example, a room at **27 °C** needs cooling to reach **24 °C**. If the AC already reads **26 °C**, the controller requests **24 °C**. If the AC reads **22 °C**, the controller requests **21.5 °C** with the default offset. The room target stays at **24 °C** in both cases.

## Install

You need Home Assistant **2026.7.0 or newer**, a room temperature sensor and an AC climate entity that supports cooling, off, a single target and a numeric current temperature. For heating, choose a separate climate entity with the corresponding heating capabilities. Using both requires room for two distinct setpoints in their shared range.

1. In HACS, add `https://github.com/yoonpooh/better-climate` as a custom repository of type **Integration**.
2. Download **Better Climate** and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration → Better Climate**. Select the original devices and the room sensor. Use the new climate entity in dashboards and schedules.

For manual installation, extract the [release ZIP](https://github.com/yoonpooh/better-climate/releases/latest) into the HA configuration directory. Check for `/config/custom_components/better_climate/manifest.json` and restart HA. The manual ZIP already contains the `custom_components` directory.

### Upgrading from 0.8.5

Back up the HA configuration, install the update and restart HA. Existing entries keep their entity IDs and settings. The new sensor checks default to disabled and heating inherits the existing tuning. Check the live room reading, targets and source states after startup. A running thermostat can resume control on restart.

To change a room, open the integration entry's menu and select **Reconfigure**. You can replace an AC, remove an optional device or clear a heating override. Turn affected devices off before disconnecting or replacing them. The virtual entity keeps its ID.

If you roll back to 0.8.5, restore the previous configuration when using 1.0-only options. Older versions ignore those options, including seasonal restrictions. Keep a disconnected appliance isolated until you have verified the active configuration.

## Choose a mode

| Mode | Operation |
| --- | --- |
| `cool` | Cooling demand starts at the target plus tolerance and ends at the target. |
| `heat` | Heating demand starts at the target minus heating tolerance and ends at the target. |
| `heat_cool` | The low target controls heating and the high target controls cooling. Inside the band, the last selected device stays selected. The initial band is 22–25 °C or its equivalent. |
| `off` | Stops reachable devices and tracks any outstanding confirmations. Check `pending_off_sources` if a device is disconnected. |

In the default configuration, a change of source requires confirmation that the other device is off. A missing confirmation blocks startup. Automatic mode checks again on recovery. A rejected manual start requires a new request.

**Cooling only** and **Heating only** limit the available modes. With two configured appliances, select a single season only when the unused appliance is physically isolated. An unavailable device may still be running. A reachable opposite device is still stopped before startup. An AC remains required for setup. Without a heater, only cooling and off are exposed.

### Tuning

| Setting | Default | Effect |
| --- | --- | --- |
| Temperature tolerance | 0.5° | Gap between the target and the threshold to start demand |
| Device setpoint offset | 0.5° | Correction around a device's internal temperature |
| Minimum adjustment interval | 10 s | Limits repeated automatic setpoint changes. Explicit changes, switching sources and fallback can take precedence. |
| Heating overrides | Empty | Set any of the above independently for a heater. Remove an override to inherit the common setting. |
| Turn the AC off while idle | Off | After 5 idle minutes, stop cooling. Wait at least 10 minutes before a controller restart and recheck demand. |
| Backup sensor | None | Takes over while the primary reading is unusable. The primary is preferred again on recovery. |
| Maximum time without a report | 0 min | A positive value expires old reports. Identical reports count. Allow for the normal reporting interval. |
| Maximum change per reading | 0° | A positive value holds a sudden jump until a second similar report arrives. |

Temperature differences use the HA temperature unit. Room readings in Celsius, Fahrenheit or Kelvin are converted. A unitless legacy sensor is treated as already using HA units. Each sensor is checked separately. If both readings fail, an active device returns to its normal thermostat target. The controller waits for valid readings before starting an inactive device. You can still request off while a source is reachable.

### Device commands

| Demand | Device setpoint before rounding |
| --- | --- |
| Cooling | Room target if the device reads above it. Otherwise, device reading minus the offset. |
| Cooling idle | Higher of the room target and device reading, plus the offset. |
| Heating | Room target if the device reads below it. Otherwise, device reading plus the offset. |
| Heating idle | Lower of the room target and device reading, minus the offset. |

Targets respect the device's range and step. Rounding preserves the direction of the correction where possible. Device limits can prevent a further adjustment. By default a satisfied device stays powered and its thermostat idles. Swing, humidity and presets remain on the original device.

A direct source power or mode change takes precedence over automatic selection. Manual target changes update the corresponding virtual target when valid. The controller recognizes its own delayed and rounded reports to avoid moving the target repeatedly.

### Optional fan

The fan follows cooling or heating and can stay on during idle. Directional fans run forward for cooling and reverse for heating. Speed starts at the lowest level and increases by one level for each 0.5 °C of demand. A 0.1 °C margin limits chatter. Unsupported features are skipped.

A fan started or adopted by a new session is stopped with that session. Restoring HA alone does not take ownership of a running fan. A manual fan stop is respected until the session or selected mode changes.

## Troubleshooting

Open **Developer tools → States**, select the virtual thermostat and check these attributes.

| What you see | What to check |
| --- | --- |
| `control_status: blocked` | Read `blocked_reason`. Check device availability, internal temperatures, range and the opposite device's actual state. |
| `stop_pending` | Inspect `pending_off_sources` and the original devices. A virtual off request alone cannot confirm physical shutdown. |
| `waiting_for_restart` | Check `cooling_restart_at`, a Unix timestamp in seconds. The idle restart delay survives HA restarts. |
| `fallback` | Inspect `sensor_used`, `sensor_status` and the active device's temperature. A reading can be invalid, stale or awaiting confirmation. |
| Unexpected setpoint | Compare the virtual target with `command_temperature`, `last_requested_temperature` and `last_command_result`. A sent temperature command can be rounded by the device. |

An explicit stop is sent to each reachable source. A failed stop retries every 30 seconds for unresolved devices. Offline devices are checked on reconnect. If all devices already reported off, one extra stop covers stale cached states. A newer accepted mode request supersedes pending work.

Use **Download diagnostics** on the integration entry for a role-based report. It includes temperatures, tuning and device states. Review it before sharing it in an [issue](https://github.com/yoonpooh/better-climate/issues).

## Development

The test suite uses temporary HA storage, simulated devices, real service dispatch and config entry reloads. It does not need access to your home.

```sh
for version in 2026.7.0 2026.12.2; do
  uv run --python 3.14 --with "homeassistant==$version" python -m unittest discover -s tests -v
  uv run --python 3.14 --with "homeassistant==$version" --with mypy mypy custom_components/better_climate --ignore-missing-imports
done
uvx ruff check .
uvx ruff format --check .
```
