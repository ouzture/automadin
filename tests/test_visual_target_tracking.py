from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4

import cv2
import numpy as np

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.visual_target_matcher import (
    VisualTargetCandidate,
    VisualTargetMatchBudgetError,
    VisualTargetMatchResult,
    VisualTargetMatchState,
)
from automadin.services.visual_target_tracking import (
    VisualTargetClickState,
    VisualTargetTemporalTracker,
    VisualTargetTrackingState,
)


def _png(image: np.ndarray) -> bytes:
    encoded, payload = cv2.imencode(".png", image)
    assert encoded
    return bytes(payload)


def _profile(
    *,
    confirmation: str = "confirm",
    movement: str = "moves",
    click_mode: str = "current_position",
    safe_point: tuple[float, float] = (0.5, 0.5),
) -> VisualTargetProfile:
    image = np.zeros((20, 20, 4), dtype=np.uint8)
    image[:, :, 3] = 255
    image[4:16, 4:16, :3] = (220, 80, 30)
    mask = np.zeros((20, 20), dtype=np.uint8)
    mask[4:16, 4:16] = 255
    example = VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(image),
        mask_png_bytes=_png(mask),
        source_width=100,
        source_height=80,
        target_box=(0.1, 0.1, 0.3, 0.35),
    )
    return VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Tracked Target",
        variation_policy={"movement": movement},
        tracking_policy={"mode": confirmation},
        click_policy={"mode": click_mode, "safe_point": safe_point},
        positive_examples=[example],
    )


def _candidate(profile: VisualTargetProfile, x: int, y: int, *, rotation: float = 0.0) -> VisualTargetCandidate:
    return VisualTargetCandidate(
        x=x,
        y=y,
        width=20,
        height=20,
        identity_score=0.95,
        negative_score=0.0,
        pose_id=profile.positive_examples[0].example_id,
        rotation_degrees=rotation,
    )


def _match(candidate: VisualTargetCandidate | None, state: VisualTargetMatchState = VisualTargetMatchState.ACCEPTED) -> VisualTargetMatchResult:
    return VisualTargetMatchResult(state, candidate, None, 1 if candidate else 0, 1 if candidate else 0)


@dataclass
class _ClickPort:
    calls: list[tuple[int, int, str, int]] = field(default_factory=list)

    def click_position(self, x: int, y: int, *, click_type: str = "single", hold_duration_ms: int = 0) -> None:
        self.calls.append((x, y, click_type, hold_duration_ms))


def test_confirmation_requires_associated_frames_before_clicking() -> None:
    profile = _profile()
    tracker = VisualTargetTemporalTracker(profile)
    port = _ClickPort()

    first = tracker.observe_match(_match(_candidate(profile, 20, 30)), 1.0)
    second = tracker.observe_match(_match(_candidate(profile, 24, 30)), 1.1)

    assert first.state is VisualTargetTrackingState.PENDING_CONFIRMATION
    assert tracker.dispatch_click(first, port, surface_size=(100, 80)).state is VisualTargetClickState.NOT_READY
    assert second.state is VisualTargetTrackingState.CONFIRMED
    clicked = tracker.dispatch_click(second, port, surface_size=(100, 80), click_type="double", hold_duration_ms=25)
    assert clicked.state is VisualTargetClickState.CLICKED
    assert port.calls == [(34, 40, "double", 25)]
    assert tracker.dispatch_click(second, port, surface_size=(100, 80)).state is VisualTargetClickState.NOT_READY


def test_resolving_safe_point_does_not_click_or_consume_confirmation() -> None:
    profile = _profile(confirmation="immediate", safe_point=(0.25, 0.75))
    tracker = VisualTargetTemporalTracker(profile)
    result = tracker.observe_match(_match(_candidate(profile, 20, 30)), 1.0)
    port = _ClickPort()

    preview = tracker.resolve_click_point(result, surface_size=(100, 80))
    clicked = tracker.dispatch_click(result, port, surface_size=(100, 80))

    assert preview.state is VisualTargetClickState.CLICKED
    assert preview.point == clicked.point
    assert clicked.point is not None
    assert port.calls == [(*clicked.point, "single", 0)]


def test_ambiguous_or_absent_evidence_never_clicks_and_brief_occlusion_reconfirms() -> None:
    profile = _profile()
    tracker = VisualTargetTemporalTracker(profile)
    port = _ClickPort()
    tracker.observe_match(_match(_candidate(profile, 20, 30)), 1.0)
    confirmed = tracker.observe_match(_match(_candidate(profile, 22, 30)), 1.1)
    assert confirmed.state is VisualTargetTrackingState.CONFIRMED

    ambiguous = tracker.observe_match(_match(_candidate(profile, 24, 30), VisualTargetMatchState.AMBIGUOUS), 1.2)
    absent = tracker.observe_match(_match(None, VisualTargetMatchState.ABSENT), 1.3)
    reentry = tracker.observe_match(_match(_candidate(profile, 26, 30)), 1.4)
    reconfirmed = tracker.observe_match(_match(_candidate(profile, 28, 30)), 1.5)

    assert ambiguous.state is VisualTargetTrackingState.AMBIGUOUS
    assert absent.state is VisualTargetTrackingState.ABSENT
    assert reentry.state is VisualTargetTrackingState.PENDING_CONFIRMATION
    assert reconfirmed.state is VisualTargetTrackingState.CONFIRMED
    assert tracker.dispatch_click(ambiguous, port, surface_size=(100, 80)).state is VisualTargetClickState.NOT_READY
    assert port.calls == []


def test_budget_overrun_is_an_inconclusive_no_click_observation(monkeypatch) -> None:
    profile = _profile(confirmation="immediate")
    tracker = VisualTargetTemporalTracker(profile)
    port = _ClickPort()

    def over_budget(*_args, **_kwargs):
        raise VisualTargetMatchBudgetError("synthetic deadline")

    monkeypatch.setattr(tracker._matcher, "match", over_budget)

    result = tracker.observe_frame(b"synthetic-frame", 1.0)

    assert result.state is VisualTargetTrackingState.INCONCLUSIVE_BUDGET
    assert result.candidate is None
    assert tracker.dispatch_click(result, port, surface_size=(100, 80)).state is VisualTargetClickState.NOT_READY
    assert port.calls == []


def test_lost_target_requires_fresh_confirmation_before_reacquisition() -> None:
    profile = _profile(confirmation="immediate")
    tracker = VisualTargetTemporalTracker(profile, max_missed_frames=1)
    assert tracker.observe_match(_match(_candidate(profile, 20, 30)), 1.0).state is VisualTargetTrackingState.CONFIRMED
    assert tracker.observe_match(_match(None, VisualTargetMatchState.ABSENT), 1.1).state is VisualTargetTrackingState.ABSENT
    assert tracker.observe_match(_match(None, VisualTargetMatchState.ABSENT), 1.2).state is VisualTargetTrackingState.LOST

    reacquired = tracker.observe_match(_match(_candidate(profile, 60, 30)), 1.3)
    reconfirmed = tracker.observe_match(_match(_candidate(profile, 62, 30)), 1.4)
    assert reacquired.state is VisualTargetTrackingState.PENDING_CONFIRMATION
    assert reconfirmed.state is VisualTargetTrackingState.CONFIRMED


def test_lead_prediction_uses_stable_motion_and_unsafe_points_do_not_click() -> None:
    profile = _profile(confirmation="immediate", click_mode="lead")
    tracker = VisualTargetTemporalTracker(profile)
    port = _ClickPort()
    tracker.observe_match(_match(_candidate(profile, 10, 30)), 1.0)
    tracker.observe_match(_match(_candidate(profile, 20, 30)), 1.1)
    confirmed = tracker.observe_match(_match(_candidate(profile, 30, 30)), 1.2)

    unsafe = tracker.dispatch_click(confirmed, port, surface_size=(20, 20))
    assert unsafe.state is VisualTargetClickState.UNSAFE
    assert port.calls == []

    predicted = tracker.dispatch_click(
        confirmed,
        port,
        surface_size=(100, 80),
        capture_to_click_latency_seconds=0.1,
    )
    assert predicted.state is VisualTargetClickState.CLICKED
    assert predicted.used_prediction
    assert port.calls[-1][:2] == (50, 40)
    assert len(port.calls) == 1


def test_safe_point_rotates_with_accepted_pose() -> None:
    profile = _profile(confirmation="immediate", safe_point=(0.2, 0.5))
    tracker = VisualTargetTemporalTracker(profile)
    port = _ClickPort()
    confirmed = tracker.observe_match(_match(_candidate(profile, 30, 20, rotation=90.0)), 1.0)

    clicked = tracker.dispatch_click(confirmed, port, surface_size=(100, 80))

    assert clicked.state is VisualTargetClickState.CLICKED
    assert clicked.point is not None
    assert clicked.point[0] == 40
    assert clicked.point[1] == 37
