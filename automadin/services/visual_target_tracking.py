"""Temporal confirmation and safe click dispatch for visual target profiles.

The tracker consumes the Phase 4 matcher result but remains independent from
flow commands and device engines.  A caller supplies the target-owned click
port only after a confirmed result, keeping ambiguity and unsafe coordinates
strictly no-click states.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

import numpy as np

from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.services.opencv_loader import load_cv2
from automadin.services.visual_target_matcher import (
    VisualTargetCandidate,
    VisualTargetMatcher,
    VisualTargetMatchBudgetError,
    VisualTargetMatchResult,
    VisualTargetMatchState,
)


cv2 = load_cv2()


DEFAULT_CONFIRMATION_FRAMES = 2
DEFAULT_MAX_MISSED_FRAMES = 2
DEFAULT_CAPTURE_TO_CLICK_LATENCY_SECONDS = 0.05
DEFAULT_MAX_LEAD_DISTANCE_PX = 80.0


class VisualTargetTrackingState(str, Enum):
    PENDING_CONFIRMATION = "pending_confirmation"
    CONFIRMED = "confirmed"
    AMBIGUOUS = "ambiguous"
    ABSENT = "absent"
    LOST = "lost"
    INCONCLUSIVE_BUDGET = "inconclusive_budget"


class VisualTargetClickState(str, Enum):
    CLICKED = "clicked"
    NOT_READY = "not_ready"
    UNSAFE = "unsafe"


class VisualTargetClickPort(Protocol):
    """The minimal target-owned click boundary used after confirmation."""

    def click_position(
        self,
        x: int,
        y: int,
        *,
        click_type: str = "single",
        hold_duration_ms: int = 0,
    ) -> None: ...


def resolve_candidate_safe_point(
    profile: VisualTargetProfile,
    candidate: VisualTargetCandidate,
) -> tuple[float, float]:
    """Transform the profile's normalized safe point into surface coordinates."""
    example = next(
        (
            item
            for item in profile.positive_examples
            if item.example_id == candidate.pose_id
        ),
        None,
    )
    if example is None:
        raise ValueError("Confirmed target pose is no longer present in its profile.")
    normalized_x, normalized_y = profile.click_policy["safe_point"]
    crop = cv2.imdecode(
        np.frombuffer(example.png_bytes, dtype=np.uint8),
        cv2.IMREAD_UNCHANGED,
    )
    if crop is None or crop.size == 0:
        raise ValueError("Confirmed target pose crop is invalid.")
    crop_height, crop_width = crop.shape[:2]
    source_x = float(normalized_x) * max(0, crop_width - 1)
    source_y = float(normalized_y) * max(0, crop_height - 1)
    rotated_x, rotated_y, rotated_width, rotated_height = _rotate_point(
        source_x,
        source_y,
        crop_width,
        crop_height,
        candidate.rotation_degrees,
    )
    return (
        candidate.x + candidate.width * (rotated_x / max(1, rotated_width - 1)),
        candidate.y + candidate.height * (rotated_y / max(1, rotated_height - 1)),
    )


@dataclass(frozen=True, slots=True)
class VisualTargetObservation:
    timestamp: float
    candidate: VisualTargetCandidate

    @property
    def center(self) -> tuple[float, float]:
        return (
            self.candidate.x + self.candidate.width / 2.0,
            self.candidate.y + self.candidate.height / 2.0,
        )


@dataclass(frozen=True, slots=True)
class VisualTargetTrackingResult:
    state: VisualTargetTrackingState
    candidate: VisualTargetCandidate | None
    observations: tuple[VisualTargetObservation, ...]
    runner_up: VisualTargetCandidate | None = None
    rejected_candidates: tuple[VisualTargetCandidate, ...] = ()


@dataclass(frozen=True, slots=True)
class VisualTargetClickResult:
    state: VisualTargetClickState
    point: tuple[int, int] | None
    used_prediction: bool


class VisualTargetTemporalTracker:
    """Associate fresh observations and require safe temporal confirmation."""

    def __init__(
        self,
        profile: VisualTargetProfile,
        *,
        confirmation_frames: int = DEFAULT_CONFIRMATION_FRAMES,
        max_missed_frames: int = DEFAULT_MAX_MISSED_FRAMES,
    ) -> None:
        if confirmation_frames <= 0 or max_missed_frames < 0:
            raise ValueError("tracking limits must be non-negative and confirmation positive")
        self._profile = profile
        self._matcher = VisualTargetMatcher(profile)
        self._confirmation_frames = int(confirmation_frames)
        self._max_missed_frames = int(max_missed_frames)
        self._observations: list[VisualTargetObservation] = []
        self._consecutive = 0
        self._missed = 0
        self._must_reconfirm = False
        self._click_consumed = False
        self._runner_up: VisualTargetCandidate | None = None
        self._rejected_candidates: tuple[VisualTargetCandidate, ...] = ()

    def observe_frame(
        self,
        frame_png_bytes: bytes,
        timestamp: float,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> VisualTargetTrackingResult:
        """Match and consume one fresh timestamped frame without clicking."""
        try:
            matched = self._matcher.match(
                frame_png_bytes,
                is_cancelled=is_cancelled,
            )
        except VisualTargetMatchBudgetError:
            matched = VisualTargetMatchResult(
                VisualTargetMatchState.INCONCLUSIVE_BUDGET,
                None,
                None,
                0,
                0,
            )
        return self.observe_match(matched, timestamp)

    def observe_match(
        self,
        result: VisualTargetMatchResult,
        timestamp: float,
    ) -> VisualTargetTrackingResult:
        """Consume one matcher result; ambiguous and absent evidence never clicks."""
        self._runner_up = result.runner_up
        self._rejected_candidates = result.rejected_candidates
        candidate = result.candidate
        if result.state is VisualTargetMatchState.INCONCLUSIVE_BUDGET:
            self._consecutive = 0
            return self._result(VisualTargetTrackingState.INCONCLUSIVE_BUDGET, None)
        if result.state is VisualTargetMatchState.AMBIGUOUS:
            self._consecutive = 0
            return self._result(VisualTargetTrackingState.AMBIGUOUS, candidate)
        if result.state is VisualTargetMatchState.ABSENT or candidate is None:
            return self._record_missing()

        observation = VisualTargetObservation(float(timestamp), candidate)
        previous = self._observations[-1] if self._observations else None
        if previous is not None and not self._is_associated(previous, observation):
            self._forget_acquisition()
            return self._result(VisualTargetTrackingState.LOST, None)

        self._observations.append(observation)
        self._observations = self._observations[-8:]
        self._missed = 0
        self._consecutive += 1
        required = self._required_confirmation_frames()
        if self._consecutive < required:
            return self._result(VisualTargetTrackingState.PENDING_CONFIRMATION, candidate)
        self._must_reconfirm = False
        return self._result(VisualTargetTrackingState.CONFIRMED, candidate)

    def dispatch_click(
        self,
        result: VisualTargetTrackingResult,
        click_port: VisualTargetClickPort,
        *,
        surface_size: tuple[int, int],
        click_type: str = "single",
        hold_duration_ms: int = 0,
        capture_to_click_latency_seconds: float = DEFAULT_CAPTURE_TO_CLICK_LATENCY_SECONDS,
        max_lead_distance_px: float = DEFAULT_MAX_LEAD_DISTANCE_PX,
    ) -> VisualTargetClickResult:
        """Click only a confirmed, in-bounds foreground point."""
        resolved = self.resolve_click_point(
            result,
            surface_size=surface_size,
            capture_to_click_latency_seconds=capture_to_click_latency_seconds,
            max_lead_distance_px=max_lead_distance_px,
        )
        if resolved.state is not VisualTargetClickState.CLICKED or resolved.point is None:
            return resolved
        x, y = resolved.point
        click_port.click_position(
            x,
            y,
            click_type=click_type,
            hold_duration_ms=max(0, int(hold_duration_ms)),
        )
        self._click_consumed = True
        return resolved

    def resolve_click_point(
        self,
        result: VisualTargetTrackingResult,
        *,
        surface_size: tuple[int, int],
        capture_to_click_latency_seconds: float = DEFAULT_CAPTURE_TO_CLICK_LATENCY_SECONDS,
        max_lead_distance_px: float = DEFAULT_MAX_LEAD_DISTANCE_PX,
    ) -> VisualTargetClickResult:
        """Resolve a confirmed click point without dispatching or consuming it."""
        if (
            result.state is not VisualTargetTrackingState.CONFIRMED
            or result.candidate is None
            or self._click_consumed
            or not self._observations
            or self._observations[-1].candidate != result.candidate
            or self._consecutive < self._required_confirmation_frames()
        ):
            return VisualTargetClickResult(VisualTargetClickState.NOT_READY, None, False)
        point = self._safe_point(result.candidate)
        used_prediction = False
        if self._profile.click_policy["mode"] == "lead":
            predicted = self._predicted_point(
                point,
                capture_to_click_latency_seconds=capture_to_click_latency_seconds,
                max_distance_px=max_lead_distance_px,
            )
            if predicted is not None:
                point = predicted
                used_prediction = True
        x, y = round(point[0]), round(point[1])
        width, height = surface_size
        if width <= 0 or height <= 0 or not 0 <= x < width or not 0 <= y < height:
            return VisualTargetClickResult(VisualTargetClickState.UNSAFE, None, used_prediction)
        return VisualTargetClickResult(VisualTargetClickState.CLICKED, (x, y), used_prediction)

    def _record_missing(self) -> VisualTargetTrackingResult:
        self._consecutive = 0
        if not self._observations:
            return self._result(VisualTargetTrackingState.ABSENT, None)
        self._missed += 1
        if self._missed <= self._max_missed_frames:
            return self._result(VisualTargetTrackingState.ABSENT, None)
        self._forget_acquisition()
        return self._result(VisualTargetTrackingState.LOST, None)

    def _forget_acquisition(self) -> None:
        self._observations.clear()
        self._consecutive = 0
        self._missed = 0
        self._must_reconfirm = True
        self._click_consumed = False

    def _required_confirmation_frames(self) -> int:
        if self._must_reconfirm:
            return max(2, self._confirmation_frames)
        if self._profile.tracking_policy["mode"] == "immediate":
            return 1
        return self._confirmation_frames

    def _is_associated(
        self,
        previous: VisualTargetObservation,
        current: VisualTargetObservation,
    ) -> bool:
        elapsed = current.timestamp - previous.timestamp
        if not 0 < elapsed <= 2.0:
            return False
        previous_center = previous.center
        current_center = current.center
        distance = math.dist(previous_center, current_center)
        movement = self._profile.variation_policy["movement"]
        speed_limit = {"stationary": 120.0, "moves": 1200.0, "moves_quickly": 4000.0}[movement]
        allowed_distance = max(12.0, speed_limit * elapsed)
        if distance > allowed_distance:
            return False
        size_ratio = (current.candidate.width * current.candidate.height) / max(
            1, previous.candidate.width * previous.candidate.height
        )
        return 0.35 <= size_ratio <= 2.85

    def _safe_point(self, candidate: VisualTargetCandidate) -> tuple[float, float]:
        return resolve_candidate_safe_point(self._profile, candidate)

    def _predicted_point(
        self,
        current_point: tuple[float, float],
        *,
        capture_to_click_latency_seconds: float,
        max_distance_px: float,
    ) -> tuple[float, float] | None:
        if len(self._observations) < 3:
            return None
        first = self._observations[0]
        last = self._observations[-1]
        elapsed = last.timestamp - first.timestamp
        if elapsed <= 0:
            return None
        velocity_x = (last.center[0] - first.center[0]) / elapsed
        velocity_y = (last.center[1] - first.center[1]) / elapsed
        residual = max(
            math.dist(
                observation.center,
                (
                    first.center[0] + velocity_x * (observation.timestamp - first.timestamp),
                    first.center[1] + velocity_y * (observation.timestamp - first.timestamp),
                ),
            )
            for observation in self._observations
        )
        if residual > 6.0:
            return None
        latency = max(0.0, float(capture_to_click_latency_seconds))
        offset_x = velocity_x * latency
        offset_y = velocity_y * latency
        distance = math.hypot(offset_x, offset_y)
        maximum = max(0.0, float(max_distance_px))
        if maximum and distance > maximum:
            scale = maximum / distance
            offset_x *= scale
            offset_y *= scale
        return current_point[0] + offset_x, current_point[1] + offset_y

    def _result(
        self,
        state: VisualTargetTrackingState,
        candidate: VisualTargetCandidate | None,
    ) -> VisualTargetTrackingResult:
        return VisualTargetTrackingResult(
            state,
            candidate,
            tuple(self._observations),
            self._runner_up,
            self._rejected_candidates,
        )


def _rotate_point(
    x: float,
    y: float,
    width: int,
    height: int,
    angle_degrees: float,
) -> tuple[float, float, int, int]:
    """Map a canonical-crop point through the same expanded rotation as Phase 4."""
    if angle_degrees == 0:
        return x, y, width, height
    radians = math.radians(angle_degrees)
    cosine, sine = abs(math.cos(radians)), abs(math.sin(radians))
    rotated_width = max(2, int(round(height * sine + width * cosine)))
    rotated_height = max(2, int(round(height * cosine + width * sine)))
    center_x, center_y = width / 2.0, height / 2.0
    translated_x, translated_y = x - center_x, y - center_y
    rotated_x = math.cos(radians) * translated_x + math.sin(radians) * translated_y
    rotated_y = -math.sin(radians) * translated_x + math.cos(radians) * translated_y
    return (
        rotated_x + rotated_width / 2.0,
        rotated_y + rotated_height / 2.0,
        rotated_width,
        rotated_height,
    )
