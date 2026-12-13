"""Runtime command for reusable, ambiguity-safe visual target profiles."""

from __future__ import annotations

from time import monotonic

from automadin.execution.context import FlowContext
from automadin.execution.executor import NonRetryableCommandError
from automadin.engine.device_controller import SwipeCapability, get_device_capability, get_device_controller
from automadin.execution.handlers.actions import _perform_click_at
from automadin.execution.handlers.detection import _take_screenshot_for_device
from automadin.models.flow import FlowCommand
from automadin.models.typed_value import ValueType
from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.models.device import AndroidDevice
from automadin.services.falling_target_session import FallingTargetSession, tracker_from_profile
from automadin.services.falling_target_decision import MOVING_PREVIEW_LAG, MOVING_PREVIEW_UNCERTAINTY, projection
from automadin.services.moving_target_input import MovingTargetInput
from automadin.services.visual_target_tracking import VisualTargetClickState, VisualTargetTemporalTracker, VisualTargetTrackingState


class _ContextClickPort:
    def __init__(self, ctx: FlowContext) -> None:
        self._ctx = ctx

    def click_position(self, x: int, y: int, *, click_type: str, hold_duration_ms: int) -> None:
        _perform_click_at(self._ctx, x, y, click_type, hold_duration_ms)


def _scalar(cmd: FlowCommand, ctx: FlowContext, name: str, value_type: ValueType, default: object) -> object:
    resolver = getattr(ctx, "resolve_command_scalar", None)
    return resolver(cmd.params.get(name, default), value_type) if callable(resolver) else cmd.params.get(name, default)


def _invocation_profile(profile: VisualTargetProfile, cmd: FlowCommand) -> VisualTargetProfile:
    data = profile.to_data_dict()
    tracking, click = dict(profile.tracking_policy), dict(profile.click_policy)
    confirmation = str(cmd.params.get("confirmation_mode", "profile"))
    if confirmation != "profile":
        tracking["mode"] = confirmation
    position = str(cmd.params.get("click_position_mode", "profile"))
    if position != "profile":
        click["mode"] = position
    return VisualTargetProfile.from_data_dict(
        {**data, "tracking_policy": tracking, "click_policy": click},
        positive_examples=list(profile.positive_examples),
        negative_examples=list(profile.negative_examples),
    )


def _surface_size(png_bytes: bytes) -> tuple[int, int]:
    import numpy as np
    from automadin.services.opencv_loader import load_cv2

    image = load_cv2().imdecode(np.frombuffer(png_bytes, dtype=np.uint8), load_cv2().IMREAD_COLOR)
    if image is None or image.size == 0:
        raise RuntimeError("click_visual_target: screenshot is invalid")
    return int(image.shape[1]), int(image.shape[0])


# Conservative estimates, not measurements: the application starts a cold ADB
# shell for each gesture, unlike the trial's warm shell. Transport latency is
# unknown, so rapid or uncertain motion is rejected by the projection budget.
_FALLING_LAG_SECONDS = .20
_FALLING_LAG_UNCERTAINTY_SECONDS = .15
_FALLING_MAX_FRAME_AGE_SECONDS = .25
_FALLING_MAX_FRAME_LAG = 8


class _FallingTargetWaitExpired(RuntimeError):
    """The recognition window ended before dispatching a gesture."""


def _run_falling(profile: VisualTargetProfile, cmd: FlowCommand, ctx: FlowContext, *, preview: bool) -> None:
    for key in ("_visual_target_x", "_visual_target_y", "_visual_target_state",
                "_visual_target_action", "_visual_target_coordinate_space"):
        ctx.set_variable(key, "")
    session = ctx.session
    if not isinstance(session.device, AndroidDevice):
        raise RuntimeError("click_visual_target: falling targets require a connected Android device")
    adb_data = session.get_data("adb_data")
    if not isinstance(adb_data, dict) or not adb_data.get("adb_path") or not adb_data.get("device_id"):
        raise RuntimeError("click_visual_target: Android session is not connected")
    source = (str(adb_data["adb_path"]), str(adb_data["device_id"]))
    swipe = None if preview else get_device_capability(session, SwipeCapability)
    if not preview and swipe is None:
        raise RuntimeError("click_visual_target: Android swipe capability is unavailable")

    def source_changed() -> bool:
        return (
            ctx.session is not session
            or session.get_data("adb_data") is not adb_data
            or (str(adb_data.get("adb_path")), str(adb_data.get("device_id"))) != source
            or (swipe is not None and get_device_controller(session) is not swipe)
        )

    timeout = max(100, int(_scalar(cmd, ctx, "timeout_ms", ValueType.DURATION_MS, 5000))) / 1000
    interval = max(20, int(_scalar(cmd, ctx, "frame_interval_ms", ValueType.DURATION_MS, 100))) / 1000
    deadline = monotonic() + timeout
    any_direction = profile.tracking_policy.get("direction", "downward") != "downward"
    motion_label = "the selected motion" if any_direction else "falling motion"
    stream = FallingTargetSession(*source)
    fast_input = None
    lag, uncertainty = _FALLING_LAG_SECONDS, _FALLING_LAG_UNCERTAINTY_SECONDS
    if any_direction and preview:
        lag, uncertainty = MOVING_PREVIEW_LAG, MOVING_PREVIEW_UNCERTAINTY
    tracker = None
    last_sequence, frames = 0, 0
    tracker_generation = None
    candidate_frames = confirmed_frames = 0
    last_frame_had_candidate = False
    last_reason = ""
    try:
        if ctx.is_stopped:
            raise RuntimeError("click_visual_target: operation cancelled")
        stream.start()
        if any_direction and not preview:
            try:
                fast_input = MovingTargetInput(*source)
                fast_input.probe()  # The first round trip includes process startup.
                measured = max(fast_input.probe(), fast_input.probe())
            except (OSError, RuntimeError):
                if fast_input is not None:
                    fast_input.close()
                fast_input = None
            else:
                lag = max(MOVING_PREVIEW_LAG, measured + fast_input.SWIPE_MS / 1000)
                uncertainty = max(MOVING_PREVIEW_UNCERTAINTY, measured)
        while not ctx.is_stopped and monotonic() < deadline:
            cycle_start = monotonic()
            if source_changed():
                raise RuntimeError("click_visual_target: Android session changed during recognition")
            generation, item = stream.snapshot()
            if generation != tracker_generation:
                tracker, last_sequence = None, 0
                tracker_generation = generation
            if item is not None and item[0] != last_sequence:
                sequence, timestamp, frame = item
                if tracker is None:
                    tracker = tracker_from_profile(profile, frame.shape)
                last_sequence = sequence
                result, _status = tracker.evaluate(frame, timestamp, interval)
                frames += 1
                last_frame_had_candidate = result is not None
                candidate_frames += int(last_frame_had_candidate)
                if ctx.is_stopped:
                    break
                if result is not None and result[4]:
                    confirmed_frames += 1
                    current_generation, latest = stream.snapshot()
                    if current_generation != generation or latest is None:
                        last_reason = "stream restarted during recognition"
                    elif not 0 <= latest[0] - sequence <= _FALLING_MAX_FRAME_LAG:
                        last_reason = "recognition fell behind the stream"
                    else:
                        now = monotonic()
                        try:
                            if not 0 <= now - timestamp <= _FALLING_MAX_FRAME_AGE_SECONDS:
                                raise ValueError("frame is too old")
                            packet = (None, timestamp, sequence, timestamp, result, None, generation, list(tracker.history))
                            px, py, *_ = projection(
                                packet, now, lag, uncertainty,
                                tracker.bounds, any_direction=any_direction,
                            )
                            x, y = stream.device_point(
                                (px, py), generation=generation, sequence=sequence,
                                max_frame_lag=_FALLING_MAX_FRAME_LAG, bounds=tracker.bounds,
                            )
                        except ValueError as exc:
                            last_reason = str(exc)
                        else:
                            if source_changed():
                                raise RuntimeError("click_visual_target: Android session changed during recognition")
                            if ctx.is_stopped:
                                break
                            if monotonic() >= deadline:
                                break
                            # Reproject after coordinate conversion; stale or changed evidence
                            # must never fall back to the last observed center.
                            final_now = monotonic()
                            try:
                                if final_now - timestamp > _FALLING_MAX_FRAME_AGE_SECONDS:
                                    raise ValueError("frame is too old")
                                px, py, *_ = projection(packet, final_now, lag, uncertainty, tracker.bounds,
                                                        any_direction=any_direction)
                                x, y = stream.device_point((px, py), generation=generation, sequence=sequence,
                                                           max_frame_lag=_FALLING_MAX_FRAME_LAG,
                                                           bounds=tracker.bounds)
                            except ValueError as exc:
                                last_reason = str(exc)
                            else:
                                if ctx.is_stopped:
                                    break
                                if source_changed():
                                    raise RuntimeError("click_visual_target: Android session changed during recognition")
                                if monotonic() >= deadline:
                                    break
                                if not preview:
                                    dispatch_start = monotonic()
                                    try:
                                        if fast_input is None:
                                            swipe.swipe(x, y, x, y, duration_ms=100)
                                        else:
                                            fast_input.swipe_once(x, y)
                                    except Exception as exc:
                                        ctx.set_variable("_visual_target_action", "delivery_unknown")
                                        raise NonRetryableCommandError(
                                            "click_visual_target: Android gesture failed; delivery is unknown and will not be retried"
                                        ) from exc
                                ctx.set_variable("_visual_target_state", "confirmed")
                                ctx.set_variable("_visual_target_frames", str(frames))
                                ctx.set_variable("_visual_target_x", str(x))
                                ctx.set_variable("_visual_target_y", str(y))
                                ctx.set_variable("_visual_target_coordinate_space", "android_display")
                                ctx.set_variable("_visual_target_action", "preview" if preview else "gesture_acknowledged")
                                listener = getattr(ctx, "listener", None)
                                if listener:
                                    if preview:
                                        listener.on_log("Falling target: preview point ready; no gesture sent.")
                                    else:
                                        elapsed_ms = round((monotonic() - dispatch_start) * 1000)
                                        try:
                                            listener.on_log(
                                                f"Visual target: frame age at dispatch "
                                                f"{round((dispatch_start - timestamp) * 1000)} ms, "
                                                f"Android acknowledged one swipe after {elapsed_ms} ms. "
                                                "Collection is unverified."
                                            )
                                        except Exception as exc:
                                            raise NonRetryableCommandError(
                                                "Swipe acknowledged; reporting failed. Gesture will not be repeated."
                                            ) from exc
                                return
            remaining = min(cycle_start + interval, deadline) - monotonic()
            if remaining > 0 and not ctx.interruptible_sleep(remaining):
                break
        if ctx.is_stopped:
            raise RuntimeError("click_visual_target: operation cancelled")
        if confirmed_frames:
            state, detail = "withheld", last_reason or "confirmation reached the time limit"
        elif candidate_frames and not last_frame_had_candidate:
            state, detail = "lost", f"the candidate disappeared before {motion_label} was confirmed"
        elif candidate_frames:
            state, detail = "unconfirmed", f"a candidate appeared but {motion_label} was not confirmed"
        elif frames:
            state, detail = "absent", "no candidate appeared in the playfield"
        else:
            state, detail = "unavailable", "no stream frames arrived"
        ctx.set_variable("_visual_target_state", state)
        ctx.set_variable("_visual_target_frames", str(frames))
        raise _FallingTargetWaitExpired(
            f"click_visual_target: no safe falling target before timeout: {detail}. "
            f"Checked {frames} frames; {candidate_frames} had a candidate, "
            f"{confirmed_frames} confirmed. No swipe sent."
        )
    finally:
        try:
            if fast_input is not None:
                fast_input.close()
        finally:
            stream.close()

def handle_click_visual_target(cmd: FlowCommand, ctx: FlowContext) -> None:
    """Acquire, confirm, and optionally click a taught target profile."""
    profile_id = str(cmd.params.get("target_profile", "")).strip()
    db = ctx._executor._db
    if not profile_id:
        raise RuntimeError("click_visual_target: choose a target profile")
    if db is None:
        raise RuntimeError("click_visual_target: database not available")
    loaded = db.load_visual_target_profile_by_id(profile_id)
    if loaded is None:
        raise RuntimeError("click_visual_target: the selected target profile does not exist")
    if loaded.recognition_mode == "falling_v1":
        preview = bool(_scalar(cmd, ctx, "preview_only", ValueType.BOOLEAN, False))
        try:
            _run_falling(loaded, cmd, ctx, preview=preview)
        except (_FallingTargetWaitExpired, NonRetryableCommandError):
            raise
        except Exception as exc:
            raise NonRetryableCommandError(str(exc)) from exc
        return
    profile = _invocation_profile(loaded, cmd)
    timeout_ms = max(100, int(_scalar(cmd, ctx, "timeout_ms", ValueType.DURATION_MS, 5000)))
    interval_ms = max(20, int(_scalar(cmd, ctx, "frame_interval_ms", ValueType.DURATION_MS, 100)))
    preview_only = bool(_scalar(cmd, ctx, "preview_only", ValueType.BOOLEAN, False))
    tracker, frames = VisualTargetTemporalTracker(profile), 0
    deadline = monotonic() + timeout_ms / 1000.0
    observed_states: set[VisualTargetTrackingState] = set()
    while not ctx.is_stopped and monotonic() < deadline:
        started = monotonic()
        screenshot = _take_screenshot_for_device(ctx)
        if screenshot is None:
            raise RuntimeError("click_visual_target: failed to take screenshot")
        ctx._last_screenshot = screenshot
        result = tracker.observe_frame(screenshot, started, is_cancelled=lambda: ctx.is_stopped)
        observed_states.add(result.state)
        frames += 1
        if result.state is VisualTargetTrackingState.CONFIRMED and result.candidate is not None:
            candidate = result.candidate
            ctx.set_variable("_visual_target_state", "confirmed")
            ctx.set_variable("_visual_target_confidence", f"{candidate.identity_score:.4f}")
            ctx.set_variable("_visual_target_frames", str(frames))
            if preview_only:
                click = tracker.resolve_click_point(
                    result,
                    surface_size=_surface_size(screenshot),
                )
                if click.state is VisualTargetClickState.UNSAFE or click.point is None:
                    raise RuntimeError("click_visual_target: target click point is unsafe")
                ctx.set_variable("_visual_target_x", str(click.point[0]))
                ctx.set_variable("_visual_target_y", str(click.point[1]))
                return
            click = tracker.dispatch_click(
                result,
                _ContextClickPort(ctx),
                surface_size=_surface_size(screenshot),
                click_type=str(cmd.params.get("click", "single")),
                hold_duration_ms=int(
                    _scalar(
                        cmd,
                        ctx,
                        "hold_duration_ms",
                        ValueType.DURATION_MS,
                        0,
                    )
                ),
            )
            if click.state is VisualTargetClickState.CLICKED and click.point is not None:
                ctx.set_variable("_visual_target_x", str(click.point[0]))
                ctx.set_variable("_visual_target_y", str(click.point[1]))
                return
            if click.state is VisualTargetClickState.UNSAFE:
                raise RuntimeError("click_visual_target: target click point is unsafe")
        remaining = interval_ms / 1000.0 - (monotonic() - started)
        if remaining > 0 and not ctx.interruptible_sleep(remaining):
            break
    state = next(
        state.value
        for state in (
            VisualTargetTrackingState.LOST,
            VisualTargetTrackingState.INCONCLUSIVE_BUDGET,
            VisualTargetTrackingState.AMBIGUOUS,
            VisualTargetTrackingState.PENDING_CONFIRMATION,
            VisualTargetTrackingState.ABSENT,
        )
        if state in observed_states
    ) if observed_states else VisualTargetTrackingState.ABSENT.value
    ctx.set_variable("_visual_target_state", state)
    ctx.set_variable("_visual_target_frames", str(frames))
    if ctx.is_stopped:
        raise RuntimeError("click_visual_target: operation cancelled")
    if state == VisualTargetTrackingState.LOST.value:
        raise RuntimeError("click_visual_target: target was lost after acquisition")
    if state == VisualTargetTrackingState.INCONCLUSIVE_BUDGET.value:
        raise RuntimeError(
            "click_visual_target: this visual target could not be checked quickly enough; "
            "open the target and run Check again to simplify it"
        )
    raise RuntimeError(f"click_visual_target: target remained {state}")
