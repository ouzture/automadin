"""Bounded, in-memory capture bursts for visual-target teaching.

This service composes :mod:`screen_capture` rather than calling device engines.
Callers must run it from the target's established capture/worker boundary; it
performs no Qt work and never writes frames to disk.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from automadin.models.device import DeviceSession
from automadin.services.screen_capture import (
    CaptureError,
    CaptureFrame,
    CaptureSource,
    CaptureSourceChangedError,
    ScreenCaptureService,
)


DEFAULT_BURST_DURATION_SECONDS = 3.0
DEFAULT_MAX_BURST_ENCODED_BYTES = 96 * 1024 * 1024
DEFAULT_MAX_BURST_DECODED_BYTES = 192 * 1024 * 1024
DEFAULT_MIN_FRAME_INTERVAL_SECONDS = 0.05


class CaptureBurstError(CaptureError):
    """Base error for a burst that must be discarded rather than persisted."""


class CaptureBurstCancelledError(CaptureBurstError):
    """Capture was cooperatively cancelled and no partial burst is returned."""


class CaptureBurstSourceChangedError(CaptureBurstError):
    """The session identity changed between burst frames."""


class CaptureBurstBudgetError(CaptureBurstError):
    """The burst exceeded its bounded in-memory frame budget."""


@dataclass(frozen=True, slots=True)
class CaptureBurstFrame:
    """One validated frame with its actual monotonic capture-completion time."""

    png_bytes: bytes
    width: int
    height: int
    captured_at_monotonic: float


@dataclass(frozen=True, slots=True)
class CaptureBurst:
    """A transient sequence from one exact connected capture source."""

    source: CaptureSource
    started_at_monotonic: float
    frames: tuple[CaptureBurstFrame, ...]


class CaptureBurstService:
    """Collect validated frames serially without retaining any full burst on error."""

    def __init__(
        self,
        capture_service: ScreenCaptureService,
        *,
        default_duration_seconds: float = DEFAULT_BURST_DURATION_SECONDS,
        max_encoded_bytes: int = DEFAULT_MAX_BURST_ENCODED_BYTES,
        max_decoded_bytes: int = DEFAULT_MAX_BURST_DECODED_BYTES,
        monotonic: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        min_frame_interval_seconds: float = DEFAULT_MIN_FRAME_INTERVAL_SECONDS,
    ) -> None:
        if default_duration_seconds <= 0:
            raise ValueError("default_duration_seconds must be positive")
        if max_encoded_bytes <= 0 or max_decoded_bytes <= 0:
            raise ValueError("burst memory budgets must be positive")
        if min_frame_interval_seconds < 0:
            raise ValueError("min_frame_interval_seconds cannot be negative")
        self._capture_service = capture_service
        self._default_duration_seconds = float(default_duration_seconds)
        self._max_encoded_bytes = int(max_encoded_bytes)
        self._max_decoded_bytes = int(max_decoded_bytes)
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._min_frame_interval_seconds = float(min_frame_interval_seconds)

    def capture_session(
        self,
        session: DeviceSession,
        *,
        duration_seconds: float | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> CaptureBurst:
        """Capture a serial burst from one active session.

        Each call delegates to ``ScreenCaptureService`` so frame size, decoding,
        and exact session identity checks remain centralised. A provider is never
        called concurrently. Cancellation and every failure discard the local
        frame list rather than returning partial visual evidence.
        """
        duration = (
            self._default_duration_seconds
            if duration_seconds is None
            else float(duration_seconds)
        )
        if duration <= 0:
            raise ValueError("duration_seconds must be positive")

        started_at = self._monotonic()
        deadline = started_at + duration
        source: CaptureSource | None = None
        frames: list[CaptureBurstFrame] = []
        encoded_bytes = 0
        decoded_bytes = 0
        try:
            while self._monotonic() < deadline:
                self._raise_if_cancelled(is_cancelled)
                frame_started_at = self._monotonic()
                frame = self._capture_service.capture_session(session)
                captured_at = self._monotonic()
                self._raise_if_cancelled(is_cancelled)
                source = self._assert_same_source(source, frame)

                next_encoded_bytes = encoded_bytes + len(frame.png_bytes)
                next_decoded_bytes = decoded_bytes + (frame.width * frame.height * 4)
                if (
                    next_encoded_bytes > self._max_encoded_bytes
                    or next_decoded_bytes > self._max_decoded_bytes
                ):
                    raise CaptureBurstBudgetError(
                        "The example burst reached its in-memory limit. "
                        "Try a shorter or smaller capture."
                    )
                frames.append(
                    CaptureBurstFrame(
                        png_bytes=frame.png_bytes,
                        width=frame.width,
                        height=frame.height,
                        captured_at_monotonic=captured_at,
                    )
                )
                encoded_bytes = next_encoded_bytes
                decoded_bytes = next_decoded_bytes
                remaining_interval = self._min_frame_interval_seconds - (
                    self._monotonic() - frame_started_at
                )
                remaining_burst = deadline - self._monotonic()
                if remaining_interval > 0 and remaining_burst > 0:
                    self._sleeper(min(remaining_interval, remaining_burst))
        except CaptureSourceChangedError as exc:
            frames.clear()
            raise CaptureBurstSourceChangedError(
                "The selected target changed during the example burst. Try again."
            ) from exc
        except BaseException:
            frames.clear()
            raise

        if source is None:
            raise CaptureBurstError("The example burst did not contain any frames.")
        return CaptureBurst(
            source=source,
            started_at_monotonic=started_at,
            frames=tuple(frames),
        )

    @staticmethod
    def _raise_if_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
        if is_cancelled is not None and is_cancelled():
            raise CaptureBurstCancelledError("Example burst capture was cancelled.")

    @staticmethod
    def _assert_same_source(
        source: CaptureSource | None,
        frame: CaptureFrame,
    ) -> CaptureSource:
        if source is None:
            return frame.source
        if frame.source != source:
            raise CaptureBurstSourceChangedError(
                "The selected target changed during the example burst. Try again."
            )
        return source
