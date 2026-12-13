"""Tests for Better Climate cooling control logic."""

import importlib.util
import sys
import unittest
from pathlib import Path

CONTROL_PATH = (
    Path(__file__).parents[1] / "custom_components" / "better_climate" / "control.py"
)
SPEC = importlib.util.spec_from_file_location("better_climate_control", CONTROL_PATH)
control = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = control
SPEC.loader.exec_module(control)
calculate_control = control.calculate_control
calculate_heating_control = control.calculate_heating_control
evaluate_source_target_change = control.evaluate_source_target_change
has_finer_resolution = control.has_finer_resolution
learn_quantizer = control.learn_quantizer
matches_coarse_command = control.matches_coarse_command
round_and_clamp = control.round_and_clamp
select_heat_cool_mode = control.select_heat_cool_mode
source_reported_command = control.source_reported_command


class ControlTest(unittest.TestCase):
    """Verify the two-state cooling controller."""

    def test_hysteresis_and_forced_setpoint(self) -> None:
        result = calculate_control(
            room_temperature=24.4,
            target_temperature=24.0,
            internal_temperature=23.0,
            cooling_required=False,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertTrue(result.cooling_required)
        self.assertEqual(result.command_temperature, 22.5)

        result = calculate_control(
            room_temperature=24.0,
            target_temperature=24.0,
            internal_temperature=23.0,
            cooling_required=True,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertFalse(result.cooling_required)
        self.assertEqual(result.command_temperature, 24.5)

    def test_holds_state_inside_hysteresis_band(self) -> None:
        result = calculate_control(
            room_temperature=24.2,
            target_temperature=24.0,
            internal_temperature=24.0,
            cooling_required=False,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertFalse(result.cooling_required)
        self.assertEqual(result.command_temperature, 24.5)

    def test_idle_setpoint_is_stable_across_internal_sensor_rounding(self) -> None:
        commands = {
            calculate_control(
                room_temperature=24.1,
                target_temperature=24.0,
                internal_temperature=internal,
                cooling_required=False,
                hysteresis=0.3,
                force_offset=0.5,
                minimum=18,
                maximum=30,
                step=0.5,
            ).command_temperature
            for internal in (23.5, 24.0)
        }

        self.assertEqual(commands, {24.5})

    def test_forces_cooling_off_when_internal_sensor_is_high(self) -> None:
        result = calculate_control(
            room_temperature=24.0,
            target_temperature=24.0,
            internal_temperature=26.0,
            cooling_required=True,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertFalse(result.cooling_required)
        self.assertEqual(result.command_temperature, 26.5)

    def test_rounds_half_up_and_clamps_to_device_limits(self) -> None:
        result = calculate_control(
            room_temperature=30,
            target_temperature=24,
            internal_temperature=18,
            cooling_required=False,
            hysteresis=0.3,
            force_offset=0.75,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertEqual(result.command_temperature, 18)

        result = calculate_control(
            room_temperature=30,
            target_temperature=24,
            internal_temperature=26,
            cooling_required=False,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=18,
            maximum=30,
            step=0.5,
        )
        self.assertEqual(result.command_temperature, 24)

    def test_rejects_invalid_temperature_step(self) -> None:
        with self.assertRaises(ValueError):
            calculate_control(
                room_temperature=24,
                target_temperature=24,
                internal_temperature=24,
                cooling_required=False,
                hysteresis=0.3,
                force_offset=0.5,
                minimum=18,
                maximum=30,
                step=0,
            )


class HeatingControlTest(unittest.TestCase):
    """Verify external-sensor heating control."""

    def test_hysteresis_and_forced_setpoint(self) -> None:
        result = calculate_heating_control(
            room_temperature=23.7,
            target_temperature=24.0,
            internal_temperature=25.0,
            heating_required=False,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=5,
            maximum=40,
            step=0.5,
        )
        self.assertTrue(result.heating_required)
        self.assertEqual(result.command_temperature, 25.5)

        result = calculate_heating_control(
            room_temperature=24.0,
            target_temperature=24.0,
            internal_temperature=23.0,
            heating_required=True,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=5,
            maximum=40,
            step=0.5,
        )
        self.assertFalse(result.heating_required)
        self.assertEqual(result.command_temperature, 22.5)

    def test_holds_state_inside_hysteresis_band(self) -> None:
        result = calculate_heating_control(
            room_temperature=23.8,
            target_temperature=24.0,
            internal_temperature=24.0,
            heating_required=False,
            hysteresis=0.3,
            force_offset=0.5,
            minimum=5,
            maximum=40,
            step=0.5,
        )
        self.assertFalse(result.heating_required)
        self.assertEqual(result.command_temperature, 23.5)

    def test_rounds_and_clamps_to_boiler_limits(self) -> None:
        result = calculate_heating_control(
            room_temperature=10,
            target_temperature=24,
            internal_temperature=40,
            heating_required=False,
            hysteresis=0.3,
            force_offset=0.75,
            minimum=5,
            maximum=40,
            step=0.5,
        )
        self.assertTrue(result.heating_required)
        self.assertEqual(result.command_temperature, 40)

    def test_rejects_invalid_temperature_step(self) -> None:
        with self.assertRaises(ValueError):
            calculate_heating_control(
                room_temperature=24,
                target_temperature=24,
                internal_temperature=24,
                heating_required=False,
                hysteresis=0.3,
                force_offset=0.5,
                minimum=5,
                maximum=40,
                step=0,
            )


class SourceSynchronizationTest(unittest.TestCase):
    """Verify original-source target synchronization."""

    def test_ignores_the_wrappers_own_command(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=24.0,
                new_target=22.5,
                expected_targets=[23.0, 22.5],
                step=0.5,
            ),
            (False, 1),
        )

    def test_adopts_a_manual_source_change(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=22.5,
                new_target=25.0,
                expected_targets=[23.0],
                step=0.5,
            ),
            (True, None),
        )

    def test_unrelated_event_does_not_consume_expected_command(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=24.0,
                new_target=24.0,
                expected_targets=[22.5],
                step=0.5,
            ),
            (False, None),
        )

    def test_ignores_sub_step_noise(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=24.0,
                new_target=24.1,
                expected_targets=[],
                step=0.5,
            ),
            (False, None),
        )

    def test_rejects_invalid_temperature_step(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_source_target_change(
                old_target=24,
                new_target=25,
                expected_targets=[],
                step=0,
            )

    def test_coarse_echo_is_opt_in(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=22.0,
                new_target=23.0,
                expected_targets=[23.5],
                step=0.5,
            ),
            (True, None),
        )

    def test_coarse_floor_or_round_of_a_pending_command_is_not_adopted(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=22.0,
                new_target=23.0,
                expected_targets=[23.5],
                step=0.5,
                coarser_targets=[23.5],
            ),
            (False, None),
        )
        self.assertEqual(
            evaluate_source_target_change(
                old_target=23.5,
                new_target=24.0,
                expected_targets=[23.5],
                step=0.5,
                coarser_targets=[23.5],
            ),
            (False, None),
        )

    def test_manual_change_is_adopted_while_a_coarse_command_is_pending(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=23.0,
                new_target=21.0,
                expected_targets=[23.5],
                step=0.5,
                coarser_targets=[23.5],
            ),
            (True, None),
        )

    def test_learned_floor_quantizer_does_not_hide_the_opposite_snap(self) -> None:
        self.assertEqual(
            evaluate_source_target_change(
                old_target=23.0,
                new_target=24.0,
                expected_targets=[23.5],
                step=0.5,
                coarser_targets=[23.5],
                quantizer="floor",
            ),
            (True, None),
        )
        self.assertFalse(
            source_reported_command(
                24.0, 23.5, 0.5, allow_coarser=True, quantizer="floor"
            )
        )
        self.assertTrue(
            source_reported_command(
                23.0, 23.5, 0.5, allow_coarser=True, quantizer="floor"
            )
        )
        self.assertTrue(source_reported_command(23.5, 23.5, 0.5, allow_coarser=False))

    def test_quantizer_learning_distinguishes_floor_from_half_up(self) -> None:
        self.assertEqual(learn_quantizer(23.0, 23.5, 0.5), "floor")
        self.assertEqual(learn_quantizer(24.0, 23.5, 0.5), "up")
        self.assertIsNone(learn_quantizer(22.0, 23.5, 0.5))
        self.assertIsNone(learn_quantizer(23.5, 23.5, 0.5))
        self.assertTrue(matches_coarse_command(15.0, 15.5, 0.5))
        self.assertFalse(matches_coarse_command(15.5, 15.5, 0.5))
        self.assertTrue(has_finer_resolution(23.5, 0.5))
        self.assertFalse(has_finer_resolution(23.0, 0.5))


class TargetNormalizationTest(unittest.TestCase):
    """Verify virtual and fallback target normalization."""

    def test_rounds_half_up_and_clamps(self) -> None:
        self.assertEqual(
            round_and_clamp(24.25, minimum=18, maximum=30, step=0.5),
            24.5,
        )
        self.assertEqual(
            round_and_clamp(50, minimum=18, maximum=30, step=0.5),
            30,
        )

    def test_rejects_invalid_temperature_step(self) -> None:
        with self.assertRaises(ValueError):
            round_and_clamp(24, minimum=18, maximum=30, step=0)

    def test_rejects_non_finite_or_inverted_ranges(self) -> None:
        with self.assertRaises(ValueError):
            round_and_clamp(float("nan"), minimum=18, maximum=30, step=0.5)
        with self.assertRaises(ValueError):
            round_and_clamp(24, minimum=30, maximum=18, step=0.5)


class HeatCoolSelectionTest(unittest.TestCase):
    """Verify heat/cool source retention and boundary switching."""

    def test_retains_active_source_inside_range(self) -> None:
        self.assertEqual(
            select_heat_cool_mode(
                room_temperature=24,
                target_low=23,
                target_high=25,
                hysteresis=0.3,
                active_mode="cool",
                last_active_mode="heat",
            ),
            "cool",
        )
        self.assertEqual(
            select_heat_cool_mode(
                room_temperature=24,
                target_low=23,
                target_high=25,
                hysteresis=0.3,
                active_mode="heat",
                last_active_mode="cool",
            ),
            "heat",
        )

    def test_switches_only_after_opposite_boundary(self) -> None:
        self.assertEqual(
            select_heat_cool_mode(
                room_temperature=22.7,
                target_low=23,
                target_high=25,
                hysteresis=0.3,
                active_mode="cool",
                last_active_mode="cool",
            ),
            "heat",
        )
        self.assertEqual(
            select_heat_cool_mode(
                room_temperature=25.3,
                target_low=23,
                target_high=25,
                hysteresis=0.3,
                active_mode="heat",
                last_active_mode="heat",
            ),
            "cool",
        )


class DirectionalRoundingTest(unittest.TestCase):
    """Whole-degree and coarse sources must retain demand across rounding."""

    def test_half_degree_correction_survives_coarser_devices(self):
        for step in (0.5, 1, 2):
            for internal in (22, 23.9, 24, 24.1, 26):
                for heating in (False, True):
                    for demand in (False, True):
                        with self.subTest(
                            step=step, internal=internal, heating=heating, demand=demand
                        ):
                            positive = demand == heating
                            room = 20 if positive else 28
                            options = {
                                "room_temperature": room,
                                "internal_temperature": internal,
                                "target_temperature": 24,
                                "force_offset": 0.5,
                                "minimum": 16,
                                "maximum": 32,
                                "step": step,
                                "hysteresis": 0.5,
                            }
                            if heating:
                                result = calculate_heating_control(
                                    **options, heating_required=False
                                )
                                self.assertEqual(result.heating_required, demand)
                            else:
                                result = calculate_control(
                                    **options, cooling_required=False
                                )
                                self.assertEqual(result.cooling_required, demand)
                            if positive:
                                self.assertGreater(result.command_temperature, internal)
                            else:
                                self.assertLess(result.command_temperature, internal)
                            self.assertAlmostEqual(result.command_temperature % step, 0)

    def test_corrections_obey_hardware_limits(self):
        options = {
            "target_temperature": 24,
            "force_offset": 1,
            "minimum": 18,
            "maximum": 30,
            "step": 1,
            "hysteresis": 0.5,
        }
        cold = calculate_control(
            room_temperature=28,
            internal_temperature=18,
            cooling_required=False,
            **options,
        )
        hot = calculate_heating_control(
            room_temperature=20,
            internal_temperature=30,
            heating_required=False,
            **options,
        )
        self.assertEqual(cold.command_temperature, 18)
        self.assertEqual(hot.command_temperature, 30)

    def test_direct_target_when_internal_sensor_already_calls_for_action(self):
        params = {
            "target_temperature": 24,
            "force_offset": 0.5,
            "minimum": 16,
            "maximum": 30,
            "step": 0.5,
            "hysteresis": 0.5,
        }
        self.assertEqual(
            calculate_control(
                room_temperature=27,
                internal_temperature=26,
                cooling_required=False,
                **params,
            ).command_temperature,
            24,
        )
        self.assertEqual(
            calculate_heating_control(
                room_temperature=21,
                internal_temperature=22,
                heating_required=False,
                **params,
            ).command_temperature,
            24,
        )


if __name__ == "__main__":
    unittest.main()
