from __future__ import annotations

import io

import pytest
from PIL import Image

from automadin.models.device import AndroidDevice, DeviceSession
from automadin.services.capture_burst import (
    CaptureBurstBudgetError,
    CaptureBurstCancelledError,
    CaptureBurstService,
    CaptureBurstSourceChangedError,
)
from automadin.services.screen_capture import ScreenCaptureService


def _png_bytes() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (8, 6), (40, 120, 200)).save(output, format="PNG")
    return output.getvalue()


class _Clock:
    def __init__(self, now: float = 10.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


class _Port:
    def __init__(self, session: DeviceSession, clock: _Clock, *, step: float) -> None:
        self.sessions = {session.session_id: session}
        self.clock = clock
        self.step = step
        self.calls = 0
        self.payload = _png_bytes()

    def get_session(self, session_id: str) -> DeviceSession | None:
        return self.sessions.get(session_id)

    def take_screenshot(self, _session: DeviceSession) -> bytes:
        self.calls += 1
        self.clock.now += self.step
        return self.payload


def _service(
    *, step: float = 0.75
) -> tuple[CaptureBurstService, ScreenCaptureService, _Port, _Clock, DeviceSession]:
    clock = _Clock()
    session = DeviceSession(device=AndroidDevice("synthetic-device"))
    port = _Port(session, clock, step=step)
    capture_service = ScreenCaptureService(port)
    return CaptureBurstService(capture_service, monotonic=clock.monotonic), capture_service, port, clock, session


def test_capture_burst_uses_actual_timestamps_and_provider_cadence() -> None:
    service, _capture_service, port, _clock, session = _service(step=0.8)

    burst = service.capture_session(session, duration_seconds=3.0)

    assert port.calls == 4
    assert burst.source.session_id == session.session_id
    assert [frame.captured_at_monotonic for frame in burst.frames] == pytest.approx([
        10.8,
        11.6,
        12.4,
        13.2,
    ])
    assert all(frame.png_bytes.startswith(b"\x89PNG") for frame in burst.frames)


def test_slow_provider_is_not_parallelised_or_assumed_to_have_fixed_frame_rate() -> None:
    service, _capture_service, port, _clock, session = _service(step=1.2)

    burst = service.capture_session(session, duration_seconds=3.0)

    assert port.calls == len(burst.frames) == 3
    assert [frame.captured_at_monotonic for frame in burst.frames] == pytest.approx(
        [11.2, 12.4, 13.6]
    )


def test_fast_provider_is_throttled_to_bounded_capture_cadence() -> None:
    _service_instance, capture_service, port, clock, session = _service(step=0.0)
    sleeps: list[float] = []

    def advance(seconds: float) -> None:
        sleeps.append(seconds)
        clock.now += seconds

    service = CaptureBurstService(
        capture_service,
        monotonic=clock.monotonic,
        sleeper=advance,
        min_frame_interval_seconds=0.05,
    )

    burst = service.capture_session(session, duration_seconds=0.16)

    assert len(burst.frames) == port.calls == 4
    assert sleeps == pytest.approx([0.05, 0.05, 0.05, 0.01])


def test_capture_burst_cancellation_discards_partial_frames() -> None:
    service, _capture_service, port, clock, session = _service(step=0.5)

    with pytest.raises(CaptureBurstCancelledError):
        service.capture_session(
            session,
            duration_seconds=3.0,
            is_cancelled=lambda: clock.now >= 11.0,
        )

    assert port.calls == 2


def test_capture_burst_rejects_source_change_between_frames() -> None:
    service, _capture_service, port, _clock, session = _service(step=0.5)
    original_capture = port.take_screenshot

    def change_after_second_capture(active: DeviceSession) -> bytes:
        payload = original_capture(active)
        if port.calls == 2:
            active.device = AndroidDevice("replacement-device")
        return payload

    port.take_screenshot = change_after_second_capture  # type: ignore[method-assign]

    with pytest.raises(CaptureBurstSourceChangedError, match="target changed"):
        service.capture_session(session, duration_seconds=3.0)


def test_capture_burst_enforces_total_memory_budget_without_files() -> None:
    service, capture_service, _port, clock, session = _service(step=0.5)
    limited = CaptureBurstService(
        capture_service,
        max_encoded_bytes=len(_png_bytes()),
        monotonic=clock.monotonic,
    )

    with pytest.raises(CaptureBurstBudgetError, match="in-memory limit"):
        limited.capture_session(session, duration_seconds=3.0)
