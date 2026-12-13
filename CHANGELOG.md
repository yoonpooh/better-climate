# Better Climate changelog

## [1.0.0](https://github.com/yoonpooh/better-climate/compare/v0.8.5...v1.0.0) · 2026-12-13

### Power and recovery

- A newer stop request interrupts pending mode confirmation. A manual device stop cancels the previous request, including automatic operation.
- Stop reachable devices together and retry unresolved stops individually. Recheck offline equipment when it reconnects. Late activation reports get a bounded immediate response and a delayed retry if needed.
- Confirm the opposite device is off before starting the next one. Keep automatic selection through temporary outages. Stop the outgoing device if the next one lacks a reading or is waiting for its cooling restart delay.
- Keep off accessible with a reachable source during a room sensor failure. Return an active source to its thermostat target until valid readings return.
- Respect the ten-minute delay after idle cooling shutdown across restarts and explicit cooling requests.

### Room settings

- Choose all configured modes, cooling only or heating only. When both appliances are configured, single-season operation assumes the excluded appliance is physically isolated.
- Add an optional backup temperature sensor, report timeout and sudden-change check. The primary sensor takes precedence again on recovery.
- Tune heating tolerance, offset and adjustment interval independently. Clearing an override restores the common setting.
- Replace an AC without changing the virtual entity ID. Remove optional devices, reject nested controllers and edit the configuration during a temporary outage.
- Set up and reconfigure rooms in English or Korean.

### Control and diagnostics

- Convert room sensor units, restore targets in the correct unit, preserve corrections on coarse devices and require distinct automatic bounds.
- Combine bursts of sensor events, track device response contexts and cancel background work on unload.
- Inspect the active sensor, control status, failure reasons, pending stops and command results from HA. Download a diagnostics report that uses role labels for devices.
- Use native climate temperature properties on current HA releases while retaining compatibility with HA 2026.7.0.

### Upgrade

Back up HA, update in HACS and restart. Version 2 config entries are retained. Legacy fan settings migrate automatically. Existing rooms use shared tuning unless overridden. Freshness and sudden-change checks are off by default. Follow the [English guide](README.md) or [한국어 안내](README.ko.md) for setup and rollback precautions.
