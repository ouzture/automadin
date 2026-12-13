from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.execution.handlers import visual_target
from automadin.models.device import AndroidDevice, DeviceSession
from automadin.models.flow import FlowCommand
from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services import falling_target_session as service
from automadin.services.falling_target_decision import projection


def _profile(target):
    ok, data = cv2.imencode(".png", target)
    assert ok
    example = VisualTargetExample(
        example_id=str(uuid4()), png_bytes=data.tobytes(), mask_png_bytes=data.tobytes(),
        source_width=540, source_height=960, target_box=(.1, .1, .2, .2),
    )
    return VisualTargetProfile(
        profile_id=str(uuid4()), name="Synthetic", recognition_mode="falling_v1",
        search_policy={"mode": "fixed_region", "region": (.1, .1, .9, .9)},
        positive_examples=[example],
    )


def _wait(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    pytest.fail("timed out")


def test_tracker_from_profile_uses_crop_and_normalized_playfield():
    target = np.random.default_rng(3).integers(0, 255, (28, 28), dtype=np.uint8)
    tracker = service.tracker_from_profile(_profile(target), (960, 540, 3))
    assert tracker.bounds == (54, 96, 486, 864)
    with pytest.raises(ValueError, match="540x960"):
        service.tracker_from_profile(_profile(target), (540, 960, 3))


@pytest.mark.parametrize(
    "direction, dx, dy, expected",
    [
        ("any", -12, 0, True), ("any", 0, -12, True), ("any", 12, -12, True),
        ("leftward", -12, 0, True), ("leftward", 12, 0, False),
        ("rightward", 12, 0, True), ("rightward", -12, 0, False),
        ("upward", 0, -12, True), ("upward", 0, 12, False),
    ],
)
def test_motion_direction_tracks_moving_crop_past_stationary_copy(direction, dx, dy, expected):
    target = np.random.default_rng(8).integers(0, 255, (28, 28, 3), dtype=np.uint8)
    profile = _profile(target)
    profile.tracking_policy["direction"] = direction
    profile = VisualTargetProfile.from_data_dict(
        profile.to_data_dict(), positive_examples=profile.positive_examples,
    )
    shape = (960, 540, 3)
    tracker = service.tracker_from_profile(profile, shape)
    for index in range(4):
        frame = np.zeros(shape, dtype=np.uint8)
        frame[150:178, 100:128] = target
        x, y = 240 + index * dx, 360 + index * dy
        frame[y:y + 28, x:x + 28] = target
        stamp = 1 + index / 10
        result, _ = tracker.evaluate(frame, stamp, .1)
    assert result is not None and result[4] is expected
    if not expected:
        return
    assert result[:2] == pytest.approx((x + 14, y + 14), abs=2)
    packet = (None, stamp, None, None, result, None, None, tracker.history)
    px, py, *_ = projection(packet, stamp, .03, .01, tracker.bounds, any_direction=True)
    assert (px, py) == pytest.approx((x + 14 + .3 * dx, y + 14 + .3 * dy), abs=2)

    # The stationary copy stays visible when the moving object disappears.
    frame[y:y + 28, x:x + 28] = 0
    assert tracker.evaluate(frame, stamp + .1, .1)[0] is None
    assert tracker.evaluate(frame, stamp + .2, .1)[0] is None


def test_tracker_discards_motion_before_a_stream_gap():
    target = np.random.default_rng(6).integers(0, 255, (30, 30), dtype=np.uint8)
    tracker = service.tracker_from_profile(_profile(target), (960, 540, 3))
    for i, stamp in enumerate((1.0, 1.1, 1.8, 1.9, 2.0)):
        frame = np.zeros((960, 540, 3), dtype=np.uint8)
        frame[200+i*6:230+i*6, 200:230] = cv2.cvtColor(target, cv2.COLOR_GRAY2BGR)
        result, _ = tracker.evaluate(frame, stamp, .1)
        assert result is not None
        assert result[4] is (i == 4)


def test_device_point_maps_to_legacy_android_display_space():
    session = service.FallingTargetSession("adb", "synthetic")
    session._display_geometry = (1080, 1920, 0)
    session._geometry_checked_at = time.monotonic()
    session._frame = (1, time.monotonic(), np.zeros((1, 1, 3)))
    assert session.device_point((125.25, 200.5)) == (250, 401)
    with pytest.raises(service.FallingTargetUnavailable, match="outside"):
        session.device_point((540, 0))


def test_device_point_rejects_stale_geometry_restart_and_lag():
    session = service.FallingTargetSession("adb", "synthetic")
    session._display_geometry = (1080, 1920, 0)
    session._geometry_checked_at = time.monotonic()
    session._generation = 2
    session._frame = (20, time.monotonic(), np.zeros((1, 1, 3)))
    with pytest.raises(service.FallingTargetUnavailable, match="restarted"):
        session.device_point((100, 200), generation=1, sequence=20)
    with pytest.raises(service.FallingTargetUnavailable, match="behind"):
        session.device_point((100, 200), generation=2, sequence=11)
    with pytest.raises(service.FallingTargetUnavailable, match="playfield"):
        session.device_point((50, 200), generation=2, sequence=20, bounds=(54, 96, 486, 864))
    session._geometry_checked_at -= 4
    with pytest.raises(service.FallingTargetUnavailable, match="geometry"):
        session.device_point((100, 200), generation=2, sequence=20)


def test_rollover_clears_old_frame_restarts_and_can_be_cancelled(monkeypatch):
    calls = []
    restarting = threading.Event()
    monkeypatch.setattr(service, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(service, "_geometry", lambda *_, **__: (1080, 1920, 0))
    monkeypatch.setattr(service, "_RESTART_DELAY", .1)

    def read_stream(self, _decoder):
        calls.append(1)
        if len(calls) == 1:
            with self._lock:
                self._sequence = 1
                self._frame = (1, time.monotonic(), np.zeros((1, 1, 3)))
            restarting.set()
            return 1
        self._stop.wait(3)
        return 0

    monkeypatch.setattr(service.FallingTargetSession, "_read_stream", read_stream)
    session = service.FallingTargetSession("adb", "synthetic")
    session.start()
    _wait(restarting.is_set)
    _wait(lambda: session.latest() is None)
    _wait(lambda: len(calls) == 2)
    session.close()
    assert all(not thread.is_alive() for thread in session._threads)


def test_geometry_rejects_landscape_and_wrong_aspect(monkeypatch):
    outputs = iter([b"Physical size: 1920x1080", b"SurfaceOrientation: 0"])
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=next(outputs)))
    with pytest.raises(service.FallingTargetUnavailable, match="portrait 9:16"):
        service._geometry("adb", "synthetic")


def test_close_interrupts_blocking_read_and_reaps_processes(monkeypatch):
    released = threading.Event()
    reading = threading.Event()
    processes = []

    class Pipe:
        def read(self, _size):
            reading.set()
            released.wait(3)
            return b""

        def close(self):
            pass

    class Process:
        def __init__(self, *_args, **kwargs):
            self.stdout = Pipe()
            self.stdin = kwargs.get("stdin")
            self.killed = False
            self.waited = False
            processes.append(self)

        def kill(self):
            self.killed = True
            released.set()

        def wait(self, timeout):
            self.waited = True

    monkeypatch.setattr(service, "_geometry", lambda *_, **__: (1080, 1920, 0))
    monkeypatch.setattr(service, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(service.subprocess, "Popen", Process)
    session = service.FallingTargetSession("adb", "synthetic")
    session.start()
    _wait(reading.is_set)
    assert session.latest() is None
    session.close()
    assert len(processes) == 2 and all(p.killed and p.waited for p in processes)
    assert all(not thread.is_alive() for thread in session._threads)
    with pytest.raises(service.FallingTargetUnavailable, match="closed"):
        session.latest()


def test_missing_decoder_is_reported_by_latest(monkeypatch):
    monkeypatch.setattr(service, "resolve_ffmpeg", lambda: None)
    session = service.FallingTargetSession("adb", "synthetic")
    session.start()
    _wait(lambda: session._error is not None)
    with pytest.raises(service.FallingTargetUnavailable, match="FFmpeg"):
        session.latest()
    session.close()


def test_stream_publishes_read_only_timestamped_frame(monkeypatch):
    released = threading.Event()
    pixels = np.full((960, 540, 3), 42, dtype=np.uint8).tobytes()
    processes = []

    class Pipe:
        def __init__(self, output):
            self.output = output

        def read(self, _size):
            if self.output is not None:
                output, self.output = self.output, None
                return output
            released.wait(3)
            return b""

        def close(self):
            pass

    class Process:
        def __init__(self, *_args, **kwargs):
            self.stdout = Pipe(pixels if processes else None)
            self.stdin = kwargs.get("stdin")
            processes.append(self)

        def kill(self):
            released.set()

        def wait(self, timeout):
            pass

    monkeypatch.setattr(service, "_geometry", lambda *_, **__: (1080, 1920, 0))
    monkeypatch.setattr(service, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(service.subprocess, "Popen", Process)
    session = service.FallingTargetSession("adb", "synthetic")
    session.start()
    _wait(lambda: session.latest() is not None)
    sequence, timestamp, frame = session.latest()
    assert sequence == 1 and 0 <= time.monotonic() - timestamp < 1
    assert frame.shape == (960, 540, 3) and frame[0, 0, 0] == 42
    assert not frame.flags.writeable
    session.close()


def test_geometry_change_invalidates_stream(monkeypatch):
    monkeypatch.setattr(service, "_geometry", lambda *_, **__: (720, 1280, 2))
    monkeypatch.setattr(service, "_GEOMETRY_INTERVAL", .01)
    session = service.FallingTargetSession("adb", "synthetic")
    session._started = True
    worker = threading.Thread(target=session._monitor_geometry, args=((720, 1280, 0),))
    worker.start()
    _wait(lambda: session._error is not None)
    with pytest.raises(service.FallingTargetUnavailable, match="geometry changed"):
        session.latest()
    session.close()
    worker.join(timeout=1)


def test_close_cancels_an_inflight_geometry_query(monkeypatch):
    entered, released = threading.Event(), threading.Event()
    processes = []

    class Process:
        def __init__(self, *_args, **_kwargs):
            self.returncode = None
            self.stdout = self.stdin = None
            processes.append(self)

        def communicate(self, timeout):
            entered.set()
            released.wait(3)
            return b"", None

        def kill(self):
            self.returncode = -1
            released.set()

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            return self.returncode

    monkeypatch.setattr(service, "resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(service.subprocess, "Popen", Process)
    session = service.FallingTargetSession("adb", "synthetic")
    session.start()
    _wait(entered.is_set)
    session.close()
    assert processes[0].returncode == -1
    assert all(not thread.is_alive() for thread in session._threads)


def test_flow_preview_matches_shared_tracker_and_never_clicks(monkeypatch):
    target = np.random.default_rng(9).integers(0, 255, (30, 30), dtype=np.uint8)
    profile = _profile(target)
    now = [100.0]
    frames = []
    for i in range(3):
        frame = np.zeros((960, 540, 3), dtype=np.uint8)
        frame[200+i*2:230+i*2, 200:230] = cv2.cvtColor(target, cv2.COLOR_GRAY2BGR)
        frames.append((i + 1, 100 + i * .1, frame))
    tracker = service.tracker_from_profile(profile, frames[0][2].shape)
    for _, timestamp, frame in frames:
        expected, _ = tracker.evaluate(frame, timestamp, .1)
    assert expected is not None and expected[4]
    from automadin.services.falling_target_decision import projection
    packet = (None, frames[-1][1], 3, None, expected, None, 1, tracker.history)
    projected = projection(packet, 100.2, .20, .15, tracker.bounds)

    class FakeStream:
        def __init__(self, adb, serial):
            assert (adb, serial) == ("adb-connected", "resolved-serial")
            self.index, self.closed = 0, False
            streams.append(self)

        def start(self):
            pass

        def snapshot(self):
            return 1, frames[self.index]

        def close(self):
            self.closed = True

        def device_point(self, point, **_kwargs):
            return round(point[0] * 2), round(point[1] * 2)

    streams = []
    values = {}
    session = DeviceSession(device=AndroidDevice(device_id="configured-id"),
                            data={"adb_data": {"adb_path": "adb-connected", "device_id": "resolved-serial"}})
    def sleep(_seconds):
        streams[0].index = min(2, streams[0].index + 1)
        now[0] = frames[streams[0].index][1]
        return True
    ctx = SimpleNamespace(
        session=session, is_stopped=False, _executor=SimpleNamespace(
            _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _: profile)),
        set_variable=values.__setitem__, interruptible_sleep=sleep,
    )
    monkeypatch.setattr(visual_target, "FallingTargetSession", FakeStream)
    monkeypatch.setattr(visual_target, "monotonic", lambda: now[0])
    monkeypatch.setattr(visual_target, "_perform_click_at", lambda *a, **k: pytest.fail("clicked"))
    visual_target.handle_click_visual_target(FlowCommand("click_visual_target", params={
        "target_profile": profile.profile_id, "preview_only": True, "frame_interval_ms": 100,
    }), ctx)
    assert (int(values["_visual_target_x"]), int(values["_visual_target_y"])) == (
        round(projected[0] * 2), round(projected[1] * 2))
    assert values["_visual_target_action"] == "preview"
    assert values["_visual_target_coordinate_space"] == "android_display"
    assert streams[0].closed

def test_flow_cancellation_closes_stream_without_result(monkeypatch):
    profile = _profile(np.random.default_rng(4).integers(0, 255, (30, 30), dtype=np.uint8))
    values, streams = {}, []
    session = DeviceSession(device=AndroidDevice(device_id="device"),
                            data={"adb_data": {"adb_path": "adb", "device_id": "device"}})
    ctx = SimpleNamespace(session=session, is_stopped=False, _executor=SimpleNamespace(
        _db=SimpleNamespace(load_visual_target_profile_by_id=lambda _: profile)),
        set_variable=values.__setitem__)

    class FakeStream:
        def __init__(self, *_):
            self.closed = False
            streams.append(self)

        def start(self):
            pass

        def snapshot(self):
            ctx.is_stopped = True
            return 1, None

        def close(self):
            self.closed = True

    ctx.interruptible_sleep = lambda _: False
    monkeypatch.setattr(visual_target, "FallingTargetSession", FakeStream)
    with pytest.raises(RuntimeError, match="cancelled"):
        visual_target.handle_click_visual_target(FlowCommand("click_visual_target", params={
            "target_profile": profile.profile_id, "preview_only": True,
        }), ctx)
    assert streams[0].closed and values["_visual_target_x"] == ""
    assert values["_visual_target_action"] == ""
