"""Pure cooling and heating control logic."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from math import ceil, floor, isfinite

_QUANTIZE_TOLERANCE = 1e-3


@dataclass(frozen=True)
class ControlResult:
    """Result of a control calculation."""

    cooling_required: bool
    command_temperature: float


@dataclass(frozen=True)
class HeatingControlResult:
    """Result of a heating control calculation."""

    heating_required: bool
    command_temperature: float


def _coarse_grids(step: float) -> Iterator[float]:
    coarse = step * 2
    while coarse < 1 - 1e-9:
        yield coarse
        coarse *= 2
    if step < 1 - 1e-9:
        yield 1.0


def _coarse_snaps(commanded: float, step: float) -> Iterator[tuple[float, float]]:
    for coarse in _coarse_grids(step):
        grid_position = commanded / coarse
        floor_value = round(floor(grid_position + 1e-9) * coarse, 6)
        up_value = round(floor(grid_position + 0.5) * coarse, 6)
        if abs(floor_value - up_value) > _QUANTIZE_TOLERANCE:
            yield floor_value, up_value


def matches_coarse_command(
    reported: float,
    commanded: float,
    step: float,
    *,
    quantizer: str | None = None,
) -> bool:
    """Return whether ``reported`` is ``commanded`` snapped onto a coarser grid.

    ``quantizer`` restricts the snap to ``floor`` or ``up`` after a source has
    shown which way it resolves half steps. ``None`` accepts either snap so the
    first coarse reading can be recognized.
    """
    if step <= 0:
        raise ValueError("step must be greater than zero")
    if abs(reported - commanded) < step / 2:
        return False
    check_floor = quantizer in (None, "floor")
    check_up = quantizer in (None, "up")
    for floor_value, up_value in _coarse_snaps(commanded, step):
        if check_floor and abs(reported - floor_value) <= _QUANTIZE_TOLERANCE:
            return True
        if check_up and abs(reported - up_value) <= _QUANTIZE_TOLERANCE:
            return True
    return False


def learn_quantizer(reported: float, commanded: float, step: float) -> str | None:
    """Return ``floor`` or ``up`` when a coarse reading identifies one of them."""
    if step <= 0:
        raise ValueError("step must be greater than zero")
    if abs(reported - commanded) < step / 2:
        return None
    learned: str | None = None
    for floor_value, up_value in _coarse_snaps(commanded, step):
        if abs(reported - floor_value) <= _QUANTIZE_TOLERANCE:
            found = "floor"
        elif abs(reported - up_value) <= _QUANTIZE_TOLERANCE:
            found = "up"
        else:
            continue
        if learned not in (None, found):
            return None
        learned = found
    return learned


def has_finer_resolution(value: float, step: float) -> bool:
    """Return whether ``value`` is on ``step`` but not on a whole degree."""
    if step <= 0:
        raise ValueError("step must be greater than zero")
    if abs(value - round(value)) <= _QUANTIZE_TOLERANCE:
        return False
    return abs(value / step - round(value / step)) <= _QUANTIZE_TOLERANCE


def source_reported_command(
    reported: float,
    commanded: float,
    step: float,
    *,
    allow_coarser: bool = False,
    quantizer: str | None = None,
) -> bool:
    """Return whether a source reading already represents ``commanded``."""
    if step <= 0:
        raise ValueError("step must be greater than zero")
    if abs(reported - commanded) < step / 2:
        return True
    if not allow_coarser:
        return False
    return matches_coarse_command(reported, commanded, step, quantizer=quantizer)


def evaluate_source_target_change(
    *,
    old_target: float | None,
    new_target: float,
    expected_targets: Sequence[float],
    step: float,
    coarser_targets: Sequence[float] = (),
    quantizer: str | None = None,
) -> tuple[bool, int | None]:
    """Return whether to adopt a source target and any matched command index."""
    if step <= 0:
        raise ValueError("step must be greater than zero")
    for index, expected_target in enumerate(expected_targets):
        if abs(new_target - expected_target) < step / 2:
            return False, index
    for expected_target in coarser_targets:
        if matches_coarse_command(
            new_target, expected_target, step, quantizer=quantizer
        ):
            return False, None
    return (
        old_target is None or abs(new_target - old_target) >= step / 2,
        None,
    )


def round_and_clamp(
    value: float,
    *,
    minimum: float,
    maximum: float,
    step: float,
) -> float:
    if not all(isfinite(item) for item in (value, minimum, maximum, step)):
        raise ValueError("temperature values must be finite")
    if step <= 0 or minimum > maximum:
        raise ValueError("invalid temperature range or step")
    value = floor(value / step + 0.5) * step
    return round(max(minimum, min(maximum, value)), 3)


def _directional_target(
    command: float,
    internal: float,
    *,
    higher: bool,
    minimum: float,
    maximum: float,
    step: float,
) -> float:
    """Keep the command on the intended side of the device reading if possible."""
    rounded = round_and_clamp(command, minimum=minimum, maximum=maximum, step=step)
    if not isfinite(internal):
        raise ValueError("internal temperature must be finite")
    if higher and rounded <= internal:
        command = (floor(internal / step + 1e-9) + 1) * step
    elif not higher and rounded >= internal:
        command = (ceil(internal / step - 1e-9) - 1) * step
    else:
        return rounded
    return round_and_clamp(command, minimum=minimum, maximum=maximum, step=step)


def calculate_control(
    *,
    room_temperature: float,
    target_temperature: float,
    internal_temperature: float,
    cooling_required: bool,
    hysteresis: float,
    force_offset: float,
    minimum: float,
    maximum: float,
    step: float,
) -> ControlResult:
    """Calculate whether to force cooling and the underlying setpoint."""
    if cooling_required:
        cooling_required = room_temperature > target_temperature
    else:
        cooling_required = room_temperature >= target_temperature + hysteresis

    command = max(target_temperature, internal_temperature) + force_offset
    if cooling_required:
        command = target_temperature
        if internal_temperature <= target_temperature:
            command = internal_temperature - force_offset

    return ControlResult(
        cooling_required,
        _directional_target(
            command,
            internal_temperature,
            higher=not cooling_required,
            minimum=minimum,
            maximum=maximum,
            step=step,
        ),
    )


def calculate_heating_control(
    *,
    room_temperature: float,
    target_temperature: float,
    internal_temperature: float,
    heating_required: bool,
    hysteresis: float,
    force_offset: float,
    minimum: float,
    maximum: float,
    step: float,
) -> HeatingControlResult:
    """Calculate whether to force heating and the underlying setpoint."""
    if heating_required:
        heating_required = room_temperature < target_temperature
    else:
        heating_required = room_temperature <= target_temperature - hysteresis

    command = min(target_temperature, internal_temperature) - force_offset
    if heating_required:
        command = target_temperature
        if internal_temperature >= target_temperature:
            command = internal_temperature + force_offset

    return HeatingControlResult(
        heating_required,
        _directional_target(
            command,
            internal_temperature,
            higher=heating_required,
            minimum=minimum,
            maximum=maximum,
            step=step,
        ),
    )


def select_heat_cool_mode(
    *,
    room_temperature: float,
    target_low: float,
    target_high: float,
    hysteresis: float,
    active_mode: str | None,
    last_active_mode: str,
    heating_hysteresis: float | None = None,
) -> str:
    """Select a source while retaining the active source inside the range."""
    heat_band = hysteresis if heating_hysteresis is None else heating_hysteresis
    if active_mode == "cool":
        return "heat" if room_temperature <= target_low - heat_band else "cool"
    if active_mode == "heat":
        return "cool" if room_temperature >= target_high + hysteresis else "heat"
    if room_temperature >= target_high + hysteresis:
        return "cool"
    if room_temperature <= target_low - heat_band:
        return "heat"
    return last_active_mode
