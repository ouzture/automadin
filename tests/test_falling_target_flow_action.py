"""Synthetic flow-to-controller checks; no Android input or capture."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace
from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.engine.device_controller import AndroidDeviceController, put_device_controller
from automadin.execution.context import FlowContext
from automadin.execution.executor import FlowExecutor, NonRetryableCommandError
from automadin.execution.handlers import visual_target
from automadin.models.device import AndroidDevice, DeviceSession
from automadin.models.flow import AutomationFlow, FlowCommand
from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.falling_target_session import FallingTargetUnavailable


def setup_case(monkeypatch, *, returncode=0, movement=2, on_map=None, empty_first_attempt=False):
    target = np.random.default_rng(20).integers(0, 255, (30, 30), dtype=np.uint8)
    _, encoded = cv2.imencode(".png", target)
    example = VisualTargetExample(example_id=str(uuid4()), png_bytes=encoded.tobytes(),
                                  mask_png_bytes=encoded.tobytes(), source_width=540,
                                  source_height=960, target_box=(.3, .2, .4, .3))
    profile = VisualTargetProfile(profile_id=str(uuid4()), name="Synthetic", recognition_mode="falling_v1",
        search_policy={"mode": "fixed_region", "region": (.1, .1, .9, .9)}, positive_examples=[example])
    frames = []
    for i in range(3):
        frame = np.zeros((960, 540, 3), dtype=np.uint8)
        frame[200+i*movement:230+i*movement, 200:230] = cv2.cvtColor(target, cv2.COLOR_GRAY2BGR)
        frames.append((i + 1, 100 + i*.1, frame))
    clock = [100.0]
    streams, commands = [], []

    class Stream:
        def __init__(self, adb, serial):
            assert (adb, serial) == ("adb", "synthetic")
            self.index, self.closed = 0, False
            self.started = clock[0]
            streams.append(self)

        def start(self):
            pass

        def snapshot(self):
            if empty_first_attempt and len(streams) == 1:
                return 1, None
            seq, _, image = frames[self.index]
            return 1, (seq, self.started + self.index * .1, image)

        def device_point(self, point, **kwargs):
            assert kwargs["generation"] == 1 and kwargs["sequence"] == 3
            assert kwargs["bounds"] == (54, 96, 486, 864)
            if on_map:
                on_map()
            return round(point[0]*2), round(point[1]*2)

        def close(self):
            self.closed = True

    def run(args, **kwargs):
        commands.append((args, kwargs))
        return subprocess.CompletedProcess(args, returncode)

    adb_data = {"adb_path": "adb", "device_id": "synthetic"}
    session = DeviceSession(device=AndroidDevice("synthetic"), data={"adb_data": adb_data})
    put_device_controller(session, AndroidDeviceController(SimpleNamespace(adb_path="adb"), adb_data,
                                                            run_command=run))
    ctx = FlowContext(session)
    def sleep(_seconds):
        stream = streams[-1]
        if stream.index < 2:
            stream.index += 1
            clock[0] = stream.started + stream.index * .1
        else:
            clock[0] += .1
        return not ctx.is_stopped
    ctx.interruptible_sleep = sleep
    executor = FlowExecutor(db=SimpleNamespace(load_visual_target_profile_by_id=lambda _: profile))
    executor.register_handler("click_visual_target", visual_target.handle_click_visual_target)
    monkeypatch.setattr(visual_target, "FallingTargetSession", Stream)
    monkeypatch.setattr(visual_target, "monotonic", lambda: clock[0])
    command = FlowCommand("click_visual_target", params={"target_profile": profile.profile_id,
        "frame_interval_ms": 100, "timeout_ms": 500}, on_error="retry", retry_count=2)
    return executor, ctx, command, commands, streams


def test_action_dispatches_one_projected_stationary_swipe(monkeypatch):
    executor, ctx, command, commands, streams = setup_case(monkeypatch)
    executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert len(commands) == 1
    args, _ = commands[0]
    assert args[:6] == ["adb", "-s", "synthetic", "shell", "input", "swipe"]
    x, y = int(ctx.get_variable("_visual_target_x")), int(ctx.get_variable("_visual_target_y"))
    assert args[6:] == [str(x), str(y), str(x), str(y), "100"]
    assert y > 2 * 219  # projected ahead of last observed center
    assert ctx.get_variable("_visual_target_action") == "gesture_acknowledged"
    assert streams[0].closed


def test_nonzero_exit_is_unknown_delivery_and_never_retried(monkeypatch):
    executor, ctx, command, commands, streams = setup_case(monkeypatch, returncode=1)
    with pytest.raises(NonRetryableCommandError, match="delivery is unknown"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert len(commands) == 1 and len(streams) == 1 and streams[0].closed
    assert ctx.get_variable("_visual_target_action") == "delivery_unknown"
    assert ctx.get_variable("_visual_target_x") == ""


def test_excessive_motion_never_falls_back_to_old_center(monkeypatch):
    executor, ctx, command, commands, streams = setup_case(monkeypatch, movement=12)
    command.on_error = "stop"
    with pytest.raises(RuntimeError, match="no safe falling target"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert not commands and len(streams) == 1 and streams[0].closed
    assert ctx.get_variable("_visual_target_state") == "withheld"


def test_empty_window_then_one_retry_sends_one_swipe(monkeypatch):
    executor, ctx, command, commands, streams = setup_case(monkeypatch, empty_first_attempt=True)
    command.retry_count = 1
    executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert len(streams) == 2 and all(stream.closed for stream in streams)
    assert len(commands) == 1
    assert ctx.get_variable("_visual_target_action") == "gesture_acknowledged"


def test_stationary_candidate_reports_unconfirmed_without_swipe(monkeypatch):
    executor, ctx, command, commands, _ = setup_case(monkeypatch, movement=0)
    with pytest.raises(RuntimeError, match="falling motion was not confirmed"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert ctx.get_variable("_visual_target_state") == "unconfirmed"
    assert not commands


def test_cancellation_at_mapping_never_dispatches(monkeypatch):
    ctx_holder = []
    executor, ctx, command, commands, streams = setup_case(monkeypatch, on_map=lambda: ctx_holder[0].stop())
    ctx_holder.append(ctx)
    with pytest.raises(RuntimeError, match="cancelled"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert not commands and streams[0].closed


def test_geometry_failure_never_dispatches(monkeypatch):
    def fail():
        raise FallingTargetUnavailable("Android display geometry is not current.")
    executor, ctx, command, commands, streams = setup_case(monkeypatch, on_map=fail)
    command.on_error = "stop"
    with pytest.raises(NonRetryableCommandError, match="geometry"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert not commands and streams[0].closed


def test_device_controller_replacement_never_dispatches(monkeypatch):
    holder = []
    executor, ctx, command, commands, streams = setup_case(
        monkeypatch, on_map=lambda: put_device_controller(holder[0].session, object()),
    )
    holder.append(ctx)
    with pytest.raises(NonRetryableCommandError, match="session changed"):
        executor.execute(AutomationFlow("synthetic", [command]), ctx)
    assert not commands and streams[0].closed
