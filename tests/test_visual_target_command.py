from __future__ import annotations

import io
from types import SimpleNamespace
from uuid import uuid4

from PIL import Image
import pytest

from automadin.execution.handlers import visual_target
from automadin.models.flow import FlowCommand
from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.services.visual_target_matcher import VisualTargetCandidate
from automadin.services.visual_target_tracking import (
    VisualTargetClickResult,
    VisualTargetClickState,
    VisualTargetTrackingResult,
    VisualTargetTrackingState,
)


def _png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (100, 80), "black").save(output, format="PNG")
    return output.getvalue()


class _Tracker:
    def __init__(self, _profile) -> None:
        self.candidate = VisualTargetCandidate(
            20, 30, 16, 12, 0.94, 0.0, str(uuid4()), 0.0
        )

    def observe_frame(self, _png_bytes, _timestamp, *, is_cancelled):
        assert not is_cancelled()
        return VisualTargetTrackingResult(
            VisualTargetTrackingState.CONFIRMED,
            self.candidate,
            (),
        )

    def dispatch_click(self, _result, port, **kwargs):
        port.click_position(
            28,
            36,
            click_type=kwargs["click_type"],
            hold_duration_ms=kwargs["hold_duration_ms"],
        )
        return VisualTargetClickResult(
            VisualTargetClickState.CLICKED,
            (28, 36),
            False,
        )


def test_runtime_command_uses_profile_tracker_and_target_click_port(monkeypatch) -> None:
    profile = VisualTargetProfile(profile_id=str(uuid4()), name="Targets/Snowflake")
    variables: dict[str, str] = {}
    clicks: list[tuple[int, int, str, int]] = []
    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _id: profile)
        ),
        is_stopped=False,
        _last_screenshot=None,
        resolve_command_scalar=lambda value, _type: value,
        set_variable=lambda name, value: variables.__setitem__(name, value),
        interruptible_sleep=lambda _seconds: True,
    )
    monkeypatch.setattr(visual_target, "VisualTargetTemporalTracker", _Tracker)
    monkeypatch.setattr(visual_target, "_take_screenshot_for_device", lambda _ctx: _png())
    monkeypatch.setattr(
        visual_target,
        "_perform_click_at",
        lambda _ctx, x, y, click_type, hold: clicks.append(
            (x, y, click_type, hold)
        ),
    )

    visual_target.handle_click_visual_target(
        FlowCommand(
            "click_visual_target",
            params={
                "target_profile": profile.profile_id,
                "click": "double",
                "hold_duration_ms": 25,
            },
        ),
        context,
    )

    assert clicks == [(28, 36, "double", 25)]
    assert variables["_visual_target_state"] == "confirmed"
    assert variables["_visual_target_x"] == "28"
    assert variables["_visual_target_y"] == "36"


def test_preview_uses_resolved_safe_point_without_clicking(monkeypatch) -> None:
    class _PreviewTracker(_Tracker):
        def resolve_click_point(self, _result, **_kwargs):
            return VisualTargetClickResult(
                VisualTargetClickState.CLICKED,
                (31, 42),
                False,
            )

    profile = VisualTargetProfile(profile_id=str(uuid4()), name="Targets/Snowflake")
    variables: dict[str, str] = {}
    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _id: profile)
        ),
        is_stopped=False,
        _last_screenshot=None,
        resolve_command_scalar=lambda value, _type: value,
        set_variable=lambda name, value: variables.__setitem__(name, value),
        interruptible_sleep=lambda _seconds: True,
    )
    monkeypatch.setattr(visual_target, "VisualTargetTemporalTracker", _PreviewTracker)
    monkeypatch.setattr(visual_target, "_take_screenshot_for_device", lambda _ctx: _png())
    monkeypatch.setattr(
        visual_target,
        "_perform_click_at",
        lambda *_args, **_kwargs: pytest.fail("preview must not click"),
    )

    visual_target.handle_click_visual_target(
        FlowCommand(
            "click_visual_target",
            params={"target_profile": profile.profile_id, "preview_only": True},
        ),
        context,
    )

    assert variables["_visual_target_x"] == "31"
    assert variables["_visual_target_y"] == "42"


@pytest.mark.parametrize(
    "tracking_state",
    [
        VisualTargetTrackingState.ABSENT,
        VisualTargetTrackingState.AMBIGUOUS,
        VisualTargetTrackingState.PENDING_CONFIRMATION,
        VisualTargetTrackingState.LOST,
        VisualTargetTrackingState.INCONCLUSIVE_BUDGET,
    ],
)
def test_runtime_preserves_distinct_timeout_state(monkeypatch, tracking_state) -> None:
    class _TimeoutTracker:
        def __init__(self, _profile) -> None:
            pass

        def observe_frame(self, _png_bytes, _timestamp, *, is_cancelled):
            assert not is_cancelled()
            return VisualTargetTrackingResult(tracking_state, None, ())

    profile = VisualTargetProfile(profile_id=str(uuid4()), name="Targets/Snowflake")
    variables: dict[str, str] = {}
    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _id: profile)
        ),
        is_stopped=False,
        _last_screenshot=None,
        resolve_command_scalar=lambda value, _type: value,
        set_variable=lambda name, value: variables.__setitem__(name, value),
        interruptible_sleep=lambda _seconds: False,
    )
    monkeypatch.setattr(visual_target, "VisualTargetTemporalTracker", _TimeoutTracker)
    monkeypatch.setattr(visual_target, "_take_screenshot_for_device", lambda _ctx: _png())

    expected_message = (
        "target was lost after acquisition"
        if tracking_state is VisualTargetTrackingState.LOST
        else (
            "could not be checked quickly enough"
            if tracking_state is VisualTargetTrackingState.INCONCLUSIVE_BUDGET
            else f"target remained {tracking_state.value}"
        )
    )
    with pytest.raises(RuntimeError, match=expected_message):
        visual_target.handle_click_visual_target(
            FlowCommand(
                "click_visual_target",
                params={"target_profile": profile.profile_id},
            ),
            context,
        )

    assert variables["_visual_target_state"] == tracking_state.value


def test_runtime_does_not_forget_a_lost_target_after_later_absent_frame(
    monkeypatch,
) -> None:
    class _LostThenAbsentTracker:
        def __init__(self, _profile) -> None:
            self.calls = 0

        def observe_frame(self, _png_bytes, _timestamp, *, is_cancelled):
            assert not is_cancelled()
            self.calls += 1
            state = (
                VisualTargetTrackingState.LOST
                if self.calls == 1
                else VisualTargetTrackingState.ABSENT
            )
            return VisualTargetTrackingResult(state, None, ())

    profile = VisualTargetProfile(profile_id=str(uuid4()), name="Targets/Snowflake")
    variables: dict[str, str] = {}
    sleep_calls = 0

    def interruptible_sleep(_seconds: float) -> bool:
        nonlocal sleep_calls
        sleep_calls += 1
        return sleep_calls < 2

    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _id: profile)
        ),
        is_stopped=False,
        _last_screenshot=None,
        resolve_command_scalar=lambda value, _type: value,
        set_variable=lambda name, value: variables.__setitem__(name, value),
        interruptible_sleep=interruptible_sleep,
    )
    monkeypatch.setattr(
        visual_target,
        "VisualTargetTemporalTracker",
        _LostThenAbsentTracker,
    )
    monkeypatch.setattr(visual_target, "_take_screenshot_for_device", lambda _ctx: _png())

    with pytest.raises(RuntimeError, match="target was lost after acquisition"):
        visual_target.handle_click_visual_target(
            FlowCommand(
                "click_visual_target",
                params={"target_profile": profile.profile_id},
            ),
            context,
        )

    assert variables["_visual_target_state"] == "lost"
