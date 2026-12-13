"""Read-only Android stream and recognition setup for falling targets.

Frames are 540x960 BGR arrays. Timestamps are local monotonic arrival times,
not device capture times. The caller owns and must close each session.
"""
from __future__ import annotations

import math
import re
import subprocess
import threading
import time

import cv2
import numpy as np

from automadin.runtime import resolve_ffmpeg
from automadin.services.falling_target_trial import Tracker
from automadin.subprocess_utils import HIDDEN_PROCESS_CREATION_FLAGS

STREAM_WIDTH = 540
STREAM_HEIGHT = 960
MAX_FRAME_AGE_SECONDS = 1.0
MAX_TRACK_GAP_SECONDS = 0.5
_GEOMETRY_INTERVAL = 2.0
_RESTART_DELAY = 0.6
MAX_GEOMETRY_AGE_SECONDS = 3.0


class FallingTargetUnavailable(RuntimeError):
    """The stream or its device can no longer provide trustworthy frames."""


def _geometry(adb_path: str, serial: str, *, query=None) -> tuple[int, int, int]:
    def _default_query(*args: str) -> str:
        result = subprocess.run(
            [adb_path, "-s", serial, "shell", *args], capture_output=True,
            timeout=2, check=True, creationflags=HIDDEN_PROCESS_CREATION_FLAGS,
        )
        return result.stdout.decode("utf-8", errors="replace")

    if query is not None:
        run_query = query
    else:
        run_query = _default_query

    sizes = run_query("wm", "size")
    physical = re.findall(r"Physical size:\s*(\d+)x(\d+)", sizes)
    override = re.findall(r"Override size:\s*(\d+)x(\d+)", sizes)
    rotations = set(re.findall(r"SurfaceOrientation:\s*([0-3])\b", run_query("dumpsys", "input")))
    if len(physical) != 1 or len(override) > 1 or len(rotations) != 1:
        raise FallingTargetUnavailable("Cannot verify Android display size and rotation.")
    width, height = map(int, (override or physical)[0])
    rotation = int(rotations.pop())
    if rotation in (1, 3):
        width, height = height, width
    if width <= 0 or height <= 0 or width * STREAM_HEIGHT != height * STREAM_WIDTH:
        raise FallingTargetUnavailable(
            "Falling target preview requires a portrait 9:16 Android display."
        )
    return width, height, rotation


class FallingTargetSession:
    """Own one asynchronous stream; ``latest`` never waits on device I/O.

    Call ``start`` once, poll ``latest`` and always call ``close``. ``latest``
    returns None while starting, a (sequence, monotonic timestamp, BGR frame)
    tuple when available, or raises FallingTargetUnavailable on failure/closure.
    The returned frame must be treated as read-only.
    """

    def __init__(self, adb_path: str, serial: str) -> None:
        if not adb_path or not serial:
            raise ValueError("A connected Android session requires ADB and a device serial.")
        self._adb_path, self._serial = str(adb_path), str(serial)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._started = False
        self._error: str | None = None
        self._frame = None
        self._sequence = 0
        self._generation = 0
        self._display_geometry = None
        self._geometry_checked_at = 0.0
        self._processes: list[subprocess.Popen] = []
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        with self._lock:
            if self._started or self._stop.is_set():
                raise FallingTargetUnavailable("Falling target stream cannot be restarted.")
            self._started = True
            thread = threading.Thread(target=self._run, name="falling-target-stream", daemon=True)
            self._threads.append(thread)
            thread.start()

    def latest(self):
        return self.snapshot()[1]

    def snapshot(self):
        """Return stream generation and latest frame together under one lock."""
        with self._lock:
            if self._stop.is_set():
                raise FallingTargetUnavailable("Falling target stream is closed.")
            if not self._started:
                raise FallingTargetUnavailable("Falling target stream has not started.")
            if self._error:
                raise FallingTargetUnavailable(self._error)
            frame = self._frame
            if frame is not None and time.monotonic() - frame[1] > MAX_FRAME_AGE_SECONDS:
                raise FallingTargetUnavailable("Falling target stream stopped delivering timely frames.")
            return self._generation, frame

    def display_size(self) -> tuple[int, int]:
        with self._lock:
            if self._display_geometry is None:
                raise FallingTargetUnavailable("Android display geometry is unavailable.")
            return self._display_geometry[:2]

    def device_point(self, point: tuple[float, float], *, generation=None, sequence=None,
                     max_frame_lag=8, bounds=None) -> tuple[int, int]:
        """Map a stream point to verified Android display pixels."""
        with self._lock:
            if self._stop.is_set() or self._error or self._frame is None or self._display_geometry is None:
                raise FallingTargetUnavailable("Android display geometry or stream is unavailable.")
            if time.monotonic() - self._frame[1] > MAX_FRAME_AGE_SECONDS:
                raise FallingTargetUnavailable("Falling target stream stopped delivering timely frames.")
            if time.monotonic() - self._geometry_checked_at > MAX_GEOMETRY_AGE_SECONDS:
                raise FallingTargetUnavailable("Android display geometry is not current.")
            if generation is not None and generation != self._generation:
                raise FallingTargetUnavailable("Falling target stream restarted during recognition.")
            if sequence is not None and not 0 <= self._frame[0] - sequence <= max_frame_lag:
                raise FallingTargetUnavailable("Falling target recognition fell behind the stream.")
            width, height, _rotation = self._display_geometry
        x, y = point
        if not (0 <= x < STREAM_WIDTH and 0 <= y < STREAM_HEIGHT):
            raise FallingTargetUnavailable("Falling target point is outside the stream.")
        mapped = (round(x * width / STREAM_WIDTH), round(y * height / STREAM_HEIGHT))
        if not (0 <= mapped[0] < width and 0 <= mapped[1] < height):
            raise FallingTargetUnavailable("Falling target point is outside the device display.")
        if bounds is not None:
            left, top, right, bottom = bounds
            if not (math.ceil(left * width / STREAM_WIDTH) <= mapped[0] < math.ceil(right * width / STREAM_WIDTH)
                    and math.ceil(top * height / STREAM_HEIGHT) <= mapped[1] < math.ceil(bottom * height / STREAM_HEIGHT)):
                raise FallingTargetUnavailable("Falling target point is outside the device playfield.")
        return mapped

    def _fail(self, message: str) -> None:
        with self._lock:
            if not self._stop.is_set() and self._error is None:
                self._error = message
                self._frame = None
            processes = list(self._processes)
        for process in processes:
            try:
                process.kill()
            except OSError:
                pass

    def _spawn(self, args, **kwargs):
        with self._lock:
            if self._stop.is_set() or self._error:
                raise FallingTargetUnavailable("Falling target stream was stopped.")
            process = subprocess.Popen(args, creationflags=HIDDEN_PROCESS_CREATION_FLAGS, **kwargs)
            self._processes.append(process)
            return process

    def _query(self, *args: str) -> str:
        process = self._spawn(
            [self._adb_path, "-s", self._serial, "shell", *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            output, _ = process.communicate(timeout=2)
            if process.returncode:
                raise FallingTargetUnavailable("Android display geometry query failed.")
            return output.decode("utf-8", errors="replace")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)
            with self._lock:
                self._processes.remove(process)

    def _monitor_geometry(self, initial) -> None:
        while not self._stop.wait(_GEOMETRY_INTERVAL):
            try:
                checked_at = time.monotonic()
                if _geometry(self._adb_path, self._serial, query=self._query) != initial:
                    raise FallingTargetUnavailable("Android display geometry changed during preview.")
                with self._lock:
                    self._geometry_checked_at = checked_at
            except (OSError, subprocess.SubprocessError, FallingTargetUnavailable) as exc:
                self._fail(f"Falling target stream unavailable: {exc}")
                return

    def _run(self) -> None:
        try:
            decoder_path = resolve_ffmpeg()
            if not decoder_path:
                raise FallingTargetUnavailable("FFmpeg is required for falling target streaming. Open Tools → Runtime Components to install it.")
            checked_at = time.monotonic()
            initial = _geometry(self._adb_path, self._serial, query=self._query)
            with self._lock:
                self._display_geometry = initial
                self._geometry_checked_at = checked_at
            if self._stop.is_set():
                return
            monitor = threading.Thread(target=self._monitor_geometry, args=(initial,), daemon=True)
            with self._lock:
                self._threads.append(monitor)
                monitor.start()
            short_restarts = 0
            while not self._stop.is_set():
                started = time.monotonic()
                count = self._read_stream(decoder_path)
                with self._lock:
                    self._frame = None
                    failed = self._error is not None
                if self._stop.is_set() or failed:
                    return
                if not count:
                    raise FallingTargetUnavailable(
                        "Android screenrecord or FFmpeg produced no frames; streaming may be unsupported."
                    )
                short_restarts = short_restarts + 1 if time.monotonic() - started < 10 else 0
                if short_restarts > 3:
                    raise FallingTargetUnavailable("Android screenrecord repeatedly stopped; reconnect the device.")
                # Do not associate motion across the screenrecord rollover or reconnect.
                if self._stop.wait(_RESTART_DELAY):
                    return
                if _geometry(self._adb_path, self._serial, query=self._query) != initial:
                    raise FallingTargetUnavailable("Android display geometry changed during preview.")
        except (OSError, subprocess.SubprocessError, FallingTargetUnavailable) as exc:
            self._fail(f"Falling target stream unavailable: {exc}")
        finally:
            self._terminate_processes()

    def _read_stream(self, decoder_path: str) -> int:
        adb = decoder = None
        count = 0
        try:
            with self._lock:
                self._generation += 1
            adb = self._spawn(
                [self._adb_path, "-s", self._serial, "exec-out", "screenrecord",
                 "--output-format=h264", "--size", "540x960", "--time-limit", "120", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            decoder = self._spawn(
                [decoder_path, "-loglevel", "error", "-analyzeduration", "0", "-probesize", "32",
                 "-threads", "1", "-f", "h264", "-i", "pipe:0", "-an", "-vf", "scale=540:960",
                 "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"],
                stdin=adb.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            adb.stdout.close()
            size = STREAM_WIDTH * STREAM_HEIGHT * 3
            while not self._stop.is_set():
                data = bytearray()
                while len(data) < size and not self._stop.is_set():
                    chunk = decoder.stdout.read(size - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
                if len(data) != size:
                    return count
                frame = np.frombuffer(data, dtype=np.uint8).reshape(STREAM_HEIGHT, STREAM_WIDTH, 3)
                frame.flags.writeable = False
                with self._lock:
                    if self._stop.is_set() or self._error:
                        return count
                    self._sequence += 1
                    count += 1
                    self._frame = (self._sequence, time.monotonic(), frame)
            return count
        finally:
            with self._lock:
                self._frame = None
                self._generation += 1
            for process in (decoder, adb):
                if process is None:
                    continue
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                for pipe in (process.stdout, process.stdin):
                    if pipe is not None:
                        pipe.close()
                with self._lock:
                    if process in self._processes:
                        self._processes.remove(process)

    def _terminate_processes(self) -> None:
        with self._lock:
            processes = list(self._processes)
        for process in processes:
            try:
                process.kill()
            except OSError:
                pass
        for process in processes:
            try:
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def close(self) -> None:
        self._stop.set()
        self._terminate_processes()
        with self._lock:
            self._frame = None
            threads = list(self._threads)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=0.2)


class _GapAwareTracker(Tracker):
    """Discard motion evidence after a capture interruption."""

    def evaluate(self, frame, stamp, cadence):
        if self.history and stamp - self.history[-1][0] > MAX_TRACK_GAP_SECONDS:
            self.history.clear()
        return super().evaluate(frame, stamp, cadence)


def tracker_from_profile(profile, frame_shape) -> Tracker:
    """Build the trial tracker from the first approved crop and fixed playfield."""
    if profile.recognition_mode != "falling_v1":
        raise ValueError("Profile is not a falling target.")
    if not profile.positive_examples:
        raise ValueError("Falling target profile needs an approved crop.")
    if profile.search_policy["mode"] != "fixed_region":
        raise ValueError("Falling target profile needs a playfield.")
    height, width = frame_shape[:2]
    if (width, height) != (STREAM_WIDTH, STREAM_HEIGHT):
        raise ValueError("Falling target frames must be 540x960 portrait.")
    example = profile.positive_examples[0]
    if example.source_width * height != example.source_height * width:
        raise ValueError("Saved target geometry does not match the stream.")
    direction = profile.tracking_policy.get("direction", "downward")
    decode_mode = cv2.IMREAD_GRAYSCALE if direction == "downward" else cv2.IMREAD_COLOR
    crop = cv2.imdecode(np.frombuffer(example.png_bytes, dtype=np.uint8), decode_mode)
    if crop is None or not crop.size:
        raise ValueError("Saved falling target crop is invalid.")
    scale = width / example.source_width
    if scale != 1:
        crop = cv2.resize(crop, (max(1, round(crop.shape[1] * scale)),
                                  max(1, round(crop.shape[0] * scale))), interpolation=cv2.INTER_AREA)
    left, top, right, bottom = profile.search_policy["region"]
    bounds = (math.ceil(left * width), math.ceil(top * height),
              math.floor(right * width), math.floor(bottom * height))
    return _GapAwareTracker(crop, frame_shape, bounds, direction=direction)
