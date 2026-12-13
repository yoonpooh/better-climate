"""Interpret setpoint echoes without changing the virtual room target."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from time import monotonic

from .control import (
    evaluate_source_target_change,
    has_finer_resolution,
    learn_quantizer,
    matches_coarse_command,
    source_reported_command,
)

EXPECTED_TARGET_TTL = 120
COARSE_RESOLUTION_WINDOW = 15
MAX_EXPECTED_TARGETS = 8


class TargetHistory:
    """Learn the actual resolution of each source independently."""

    def __init__(self) -> None:
        self.pending: dict[str, deque[tuple[float, float]]] = {}
        self.precise: set[str] = set()
        self.coarse: set[str] = set()
        self._quantizer: dict[str, str] = {}

    def record(self, entity_id: str, temperature: float) -> tuple[float, float]:
        """Record a command before the service can send a synchronous echo."""
        expected = (temperature, monotonic())
        self.pending.setdefault(entity_id, deque(maxlen=MAX_EXPECTED_TARGETS)).append(
            expected
        )
        return expected

    def clear(self, entity_id: str) -> None:
        self.pending.pop(entity_id, None)

    def discard(self, entity_id: str, expected: tuple[float, float]) -> None:
        """An unsuccessful command must not hide a later manual change."""
        entries = self.pending.get(entity_id)
        if entries and expected in entries:
            entries.remove(expected)
            if not entries:
                self.clear(entity_id)

    def adopt(
        self,
        entity_id: str,
        old_value: float | None,
        new_target: float,
        step: float,
        *,
        manual: bool,
    ) -> bool:
        """Accept a genuine device change and keep rounded echoes out of control."""
        self._note_source_resolution(entity_id, old_value, new_target, step)
        expected_targets = self._expected_targets(entity_id)
        coarser_targets = self._coarser_targets_for(entity_id)
        adopt, _ = evaluate_source_target_change(
            old_target=old_value,
            new_target=new_target,
            expected_targets=expected_targets,
            step=step,
            coarser_targets=coarser_targets,
            quantizer=self._quantizer.get(entity_id),
        )
        if manual and old_value != new_target:
            adopt = True
        if not adopt:
            self._remember_coarse_reading(entity_id, new_target, coarser_targets, step)
            return False

        self.pending.pop(entity_id, None)
        return True

    def _expected_target_entries(self, entity_id: str) -> Sequence[tuple[float, float]]:
        """Return non-expired source commands and the time they were sent."""
        pending = self.pending.get(entity_id)
        if pending is None:
            return ()
        now = monotonic()
        while pending and now - pending[0][1] > EXPECTED_TARGET_TTL:
            pending.popleft()
        if not pending:
            self.pending.pop(entity_id, None)
        return pending

    def _expected_targets(self, entity_id: str) -> list[float]:
        """Return non-expired source commands."""
        return [
            temperature
            for temperature, _created_at in self._expected_target_entries(entity_id)
        ]

    def _command_age(self, entity_id: str, command: float, step: float) -> float | None:
        """Return the age of the newest matching command, if one is pending."""
        now = monotonic()
        entries = self._expected_target_entries(entity_id)
        for temperature, created_at in reversed(entries):
            if abs(temperature - command) < step / 2:
                return now - created_at
        return None

    def _has_fresh_command(self, entity_id: str, command: float, step: float) -> bool:
        age = self._command_age(entity_id, command, step)
        return age is not None and age <= COARSE_RESOLUTION_WINDOW

    def _allows_coarser_match(
        self, entity_id: str, command: float, step: float
    ) -> bool:
        """Return whether this source may report ``command`` on a coarser grid."""
        if entity_id in self.precise and entity_id not in self.coarse:
            return False
        if entity_id in self.coarse:
            return True
        return self._has_fresh_command(entity_id, command, step)

    def applied(
        self,
        entity_id: str,
        reported: float,
        command: float,
        step: float,
    ) -> bool:
        """Return whether the source is already at ``command``, and learn if not."""
        allow_coarser = self._allows_coarser_match(entity_id, command, step)
        quantizer = self._quantizer.get(entity_id) if allow_coarser else None
        if not source_reported_command(
            reported,
            command,
            step,
            allow_coarser=allow_coarser,
            quantizer=quantizer,
        ):
            return False
        if matches_coarse_command(reported, command, step, quantizer=quantizer):
            self._remember_coarse_reading(entity_id, reported, [command], step)
            return True
        age = self._command_age(entity_id, command, step)
        if (
            has_finer_resolution(reported, step)
            and entity_id not in self.coarse
            and age is not None
            and age > COARSE_RESOLUTION_WINDOW
        ):
            self.precise.add(entity_id)
            self._quantizer.pop(entity_id, None)
        return True

    def _coarser_targets_for(self, entity_id: str) -> list[float]:
        """Return commands whose coarse readings must not move the virtual target."""
        if entity_id in self.precise and entity_id not in self.coarse:
            return []
        entries = self._expected_target_entries(entity_id)
        if entity_id in self.coarse:
            return [temperature for temperature, _created_at in entries]
        now = monotonic()
        return [
            temperature
            for temperature, created_at in entries
            if now - created_at <= COARSE_RESOLUTION_WINDOW
        ]

    def _note_source_resolution(
        self,
        entity_id: str,
        old_target: float | None,
        new_target: float,
        step: float,
    ) -> None:
        """Remember when a source proves it can hold its advertised step."""
        if not has_finer_resolution(new_target, step):
            return
        entries = self._expected_target_entries(entity_id)
        matches_pending = any(
            abs(new_target - temperature) < step / 2
            for temperature, _created_at in entries
        )
        if matches_pending:
            now = monotonic()
            held = old_target is not None and abs(new_target - old_target) < step / 2
            aged = any(
                abs(new_target - temperature) < step / 2
                and now - created_at > COARSE_RESOLUTION_WINDOW
                for temperature, created_at in entries
            )
            if not (held and aged):
                return
        self.precise.add(entity_id)
        self.coarse.discard(entity_id)
        self._quantizer.pop(entity_id, None)

    def _remember_coarse_reading(
        self,
        entity_id: str,
        reported: float,
        commands: Sequence[float],
        step: float,
    ) -> None:
        quantizer = self._quantizer.get(entity_id)
        for command in commands:
            if not matches_coarse_command(reported, command, step, quantizer=quantizer):
                continue
            learned = learn_quantizer(reported, command, step)
            if learned and entity_id not in self._quantizer:
                self._quantizer[entity_id] = learned
            self.coarse.add(entity_id)
            self.precise.discard(entity_id)
            return
