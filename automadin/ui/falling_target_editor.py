"""Read-only falling-target teaching and stream preview."""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from uuid import uuid4

import cv2
import numpy as np
from PySide6.QtCore import QRect, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.execution.handlers.visual_target import (
    _FALLING_LAG_SECONDS, _FALLING_LAG_UNCERTAINTY_SECONDS,
    _FALLING_MAX_FRAME_AGE_SECONDS, _FALLING_MAX_FRAME_LAG,
)
from automadin.services.falling_target_decision import MOVING_PREVIEW_LAG, MOVING_PREVIEW_UNCERTAINTY, projection
from automadin.ui.theme import TARGET_OVERLAY
from automadin.ui.widgets.interactive_screenshot import InteractiveScreenshotWidget


class FallingTargetEditor(QWidget):
    saved = Signal(object)
    cancelled = Signal()

    def __init__(self, device_selector=None, existing=None, parent=None, *, save_callback=None):
        super().__init__(parent)
        self._device_selector, self._existing = device_selector, existing
        self._save_callback = save_callback
        falling = existing is not None and existing.recognition_mode == "falling_v1"
        self._region = existing.search_policy["region"] if falling else None
        self._examples = list(existing.positive_examples) if falling else []
        self._frame = self._session = self._sequence = self._timestamp = None
        self._selected_session = self._adb_data = self._source = None
        self._stream_generation = None
        self._tracker = self._future = self._selection = None
        self._overlay_result = self._overlay_point = self._point_deadline = None
        self._frozen, self._generation, self._cadence = False, 0, .1
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="falling-preview")
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)
        layout = QVBoxLayout(self)
        self._name = QLineEdit(existing.name if existing else "")
        self._name.setPlaceholderText("Target name")
        self._name.setObjectName("fallingTargetName")
        layout.addWidget(self._name)
        motion_row = QHBoxLayout()
        motion_label = QLabel("Target movement")
        self._direction = QComboBox()
        self._direction.addItem("Falls downward", "downward")
        self._direction.addItem("Moves in any direction", "any")
        self._direction.addItem("Moves upward", "upward")
        self._direction.addItem("Moves left to right", "rightward")
        self._direction.addItem("Moves right to left", "leftward")
        if falling:
            self._direction.setCurrentIndex(self._direction.findData(existing.tracking_policy.get("direction", "downward")))
        self._timer.setInterval(50 if self._direction.currentData() == "downward" else 16)
        motion_label.setBuddy(self._direction)
        motion_row.addWidget(motion_label)
        motion_row.addWidget(self._direction, 1)
        layout.addLayout(motion_row)
        self._direction.currentIndexChanged.connect(self._movement_changed)
        self._status = QLabel("Start the stream, freeze a frame, and draw the playfield and target.")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._save_status = QLabel("Saved profile" if existing else "Not yet saved")
        layout.addWidget(self._save_status)
        self._name.textChanged.connect(lambda: self._save_status.setText("Changes not saved"))
        legend = QLabel("Cyan: playfield  ·  Yellow: candidate  ·  Green: following  ·  Magenta cross: projected point (no input sent)")
        legend.setWordWrap(True)
        layout.addWidget(legend)
        controls = QHBoxLayout()
        self._stream, self._freeze = QPushButton("Start stream"), QPushButton("Freeze frame")
        self._playfield, self._target = QPushButton("Draw playfield"), QPushButton("Draw target")
        for button in (self._stream, self._freeze, self._playfield, self._target):
            controls.addWidget(button)
        layout.addLayout(controls)
        self._image = InteractiveScreenshotWidget()
        self._image.set_crop_requires_shift(False)
        self._image.crop_selected.connect(self._selected)
        layout.addWidget(self._image, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        self._cancel = QPushButton("Cancel")
        self._keep = QPushButton("Save and keep watching")
        self._keep.setObjectName("fallingSaveAndKeepWatching")
        self._keep.setVisible(save_callback is not None)
        save = QPushButton("Save and close")
        actions.addWidget(self._cancel)
        actions.addWidget(self._keep)
        actions.addWidget(save)
        layout.addLayout(actions)
        self._stream.clicked.connect(self._toggle_stream)
        self._freeze.clicked.connect(self._toggle_freeze)
        self._playfield.clicked.connect(lambda: self._begin_selection("playfield"))
        self._target.clicked.connect(lambda: self._begin_selection("target"))
        self._cancel.clicked.connect(self.cancelled)
        self._keep.clicked.connect(self._save_and_keep)
        save.clicked.connect(self._save)

    def _movement_changed(self):
        self._timer.setInterval(50 if self._direction.currentData() == "downward" else 16)
        self._generation += 1
        self._tracker = None
        self._clear_overlay()
        self._save_status.setText("Changes not saved")
        self._status.setText("Movement changed. Resume the stream to check the target." if self._frozen
                             else "Watching for the target with the selected movement.")

    def _toggle_stream(self):
        if self._session is not None:
            self._stop_stream()
            return
        selected = self._device_selector.get_selected_session() if self._device_selector else None
        data = selected.get_data("adb_data") if selected is not None else None
        if not isinstance(data, dict) or not data.get("adb_path") or not data.get("device_id"):
            self._status.setText("Connect and select an Android device to start the stream.")
            return
        try:
            from automadin.services.falling_target_session import FallingTargetSession
            self._session = FallingTargetSession(data["adb_path"], data["device_id"])
            self._session.start()
        except Exception as exc:
            self._stop_stream()
            self._status.setText(f"Could not start stream: {exc}")
            return
        self._sequence = self._timestamp = None
        self._stream_generation = None
        self._selected_session, self._adb_data = selected, data
        self._source = (str(data["adb_path"]), str(data["device_id"]))
        self._frozen = False
        self._freeze.setText("Freeze frame")
        self._stream.setText("Stop stream")
        self._status.setText("Waiting for stream frames…")
        self._timer.start()

    def _stop_stream(self):
        self._timer.stop()
        self._generation += 1
        self._tracker = None
        session, self._session = self._session, None
        self._selected_session = self._adb_data = self._source = None
        if session is not None:
            session.close()
        self._stream.setText("Start stream")
        self._clear_overlay()

    def shutdown(self):
        self._stop_stream()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _toggle_freeze(self):
        if self._frame is None:
            self._status.setText("Wait for a stream frame first.")
            return
        self._frozen = not self._frozen
        self._generation += 1
        self._tracker = None
        self._freeze.setText("Resume stream" if self._frozen else "Freeze frame")
        self._status.setText("Draw the playfield and target on this frame." if self._frozen else "Streaming read-only preview.")
        self._clear_overlay()

    def _begin_selection(self, mode):
        if not self._frozen or self._frame is None:
            self._status.setText("Freeze a frame before drawing.")
            return
        self._selection = mode
        self._status.setText(f"Drag a rectangle around the {mode}.")

    def _selected(self, rect):
        if not self._frozen or self._selection is None or self._frame is None:
            return
        h, w = self._frame.shape[:2]
        x, y = max(0, rect.x()), max(0, rect.y())
        right, bottom = min(w, x + rect.width()), min(h, y + rect.height())
        if right <= x or bottom <= y:
            return
        if self._selection == "playfield":
            self._region = (x / w, y / h, right / w, bottom / h)
        else:
            crop = self._frame[y:bottom, x:right]
            ok, png = cv2.imencode(".png", crop)
            mask_ok, mask = cv2.imencode(".png", np.full(crop.shape[:2], 255, np.uint8))
            if not ok or not mask_ok:
                self._status.setText("Could not prepare target crop.")
                return
            self._examples = [VisualTargetExample(
                example_id=str(uuid4()), png_bytes=png.tobytes(), mask_png_bytes=mask.tobytes(),
                source_width=w, source_height=h,
                target_box=(x / w, y / h, right / w, bottom / h),
            )]
        self._selection = None
        self._save_status.setText("Changes not saved")
        self._generation += 1
        self._tracker = None
        if self._region is not None and self._examples and self._session is not None:
            self._frozen = False
            self._freeze.setText("Freeze frame")
            self._status.setText("Selections ready. Watching for the target; no input will be sent.")
        else:
            self._status.setText("Draw the remaining selection on this frame.")
        if self._frozen:
            self._show_frame(self._frame)

    def _profile(self, *, require_name=True):
        if require_name and not self._name.text().strip():
            raise ValueError("Give this target a name.")
        if self._region is None or not self._examples:
            raise ValueError("Draw both a playfield and a target before saving.")
        base = self._existing
        return VisualTargetProfile(
            profile_id=base.profile_id if base else str(uuid4()),
            name=self._name.text().strip() if require_name else "Preview target",
            recognition_mode="falling_v1", search_policy={"mode": "fixed_region", "region": self._region},
            positive_examples=list(self._examples), negative_examples=list(base.negative_examples) if base else [],
            variation_policy=dict(base.variation_policy) if base else {},
            tracking_policy={**(base.tracking_policy if base else {}), "direction": self._direction.currentData()},
            click_policy=dict(base.click_policy) if base else {},
        )

    def _validated_profile(self):
        try:
            profile = self._profile()
            if self._frame is not None:
                from automadin.services.falling_target_session import tracker_from_profile
                tracker_from_profile(profile, self._frame.shape)
        except (ValueError, ImportError) as exc:
            self._status.setText(str(exc))
            return None
        return profile

    def _persist(self, profile):
        if self._save_callback is None:
            return True
        try:
            if not self._save_callback(profile):
                self._save_status.setText("Not saved; resolve the reported problem and try again.")
                return False
        except Exception as exc:
            self._save_status.setText("Not saved; try again.")
            self._status.setText(f"Could not save target: {exc}")
            return False
        self._existing = profile
        self._save_status.setText("Saved")
        self._cancel.setText("Close (discard unsaved changes)")
        return True

    def _save_and_keep(self):
        profile = self._validated_profile()
        if profile is not None and self._save_callback is not None and self._persist(profile):
            self._status.setText("Saved. Still watching; later changes require another save.")

    def _save(self):
        profile = self._validated_profile()
        if profile is None or not self._persist(profile):
            return
        self.saved.emit(profile)

    def _poll(self):
        if self._point_deadline is not None and monotonic() > self._point_deadline:
            self._clear_overlay()
        if self._session is None:
            return
        selected = self._device_selector.get_selected_session()
        data = selected.get_data("adb_data") if selected is not None else None
        if (selected is not self._selected_session or data is not self._adb_data
                or (str(data.get("adb_path")), str(data.get("device_id"))) != self._source):
            self._stop_stream()
            self._status.setText("The selected Android session changed; start the stream again.")
            return
        try:
            stream_generation, item = self._session.snapshot()
        except Exception as exc:
            self._stop_stream()
            self._status.setText(f"Stream failed: {exc}")
            return
        if self._stream_generation is not None and stream_generation != self._stream_generation:
            self._generation += 1
            self._tracker = None
            self._sequence = self._timestamp = None
            self._clear_overlay()
            self._status.setText("Stream restarted; watching for the target again.")
        self._stream_generation = stream_generation
        if self._future is not None and self._future.done():
            future, self._future = self._future, None
            try:
                generation, frame, result, message, history, bounds, timestamp, sequence, source_generation = future.result()
            except Exception as exc:
                self._tracker = None
                self._clear_overlay()
                self._status.setText(f"Preview failed: {exc}")
            else:
                if generation == self._generation and not self._frozen:
                    point = None
                    if result is not None and result[4]:
                        moving = self._direction.currentData() != "downward"
                        lag, uncertainty = (
                            (MOVING_PREVIEW_LAG, MOVING_PREVIEW_UNCERTAINTY) if moving else
                            (_FALLING_LAG_SECONDS, _FALLING_LAG_UNCERTAINTY_SECONDS)
                        )
                        try:
                            now = monotonic()
                            if source_generation != stream_generation or item is None:
                                raise ValueError("stream restarted")
                            if not 0 <= item[0] - sequence <= _FALLING_MAX_FRAME_LAG:
                                raise ValueError("recognition fell behind the stream")
                            if not 0 <= now - timestamp <= _FALLING_MAX_FRAME_AGE_SECONDS:
                                raise ValueError("frame is too old")
                            packet = (None, timestamp, sequence, timestamp, result, None, source_generation, history)
                            px, py, *_ = projection(packet, now, lag, uncertainty, bounds, any_direction=moving)
                            self._session.device_point((px, py), generation=source_generation, sequence=sequence,
                                                       max_frame_lag=_FALLING_MAX_FRAME_LAG, bounds=bounds)
                            now = monotonic()
                            if now - timestamp > _FALLING_MAX_FRAME_AGE_SECONDS:
                                raise ValueError("frame is too old")
                            px, py, *_ = projection(packet, now, lag, uncertainty, bounds, any_direction=moving)
                            self._session.device_point((px, py), generation=source_generation, sequence=sequence,
                                                       max_frame_lag=_FALLING_MAX_FRAME_LAG, bounds=bounds)
                            point = (px, py)
                        except (ValueError, RuntimeError) as exc:
                            message += f" · no projected point: {exc}"
                    self._show_frame(frame, result, point)
                    self._point_deadline = timestamp + _FALLING_MAX_FRAME_AGE_SECONDS if point else None
                    self._status.setText(message)
        if self._frozen:
            return
        if item is None or item[0] == self._sequence:
            return
        sequence, timestamp, frame = item
        self._sequence = sequence
        if self._timestamp is not None and timestamp > self._timestamp:
            self._cadence = .8 * self._cadence + .2 * (timestamp - self._timestamp)
        self._timestamp = timestamp
        frame = frame.copy()
        if not self._region or not self._examples:
            self._show_frame(frame)
            return
        if self._future is not None:
            return
        try:
            if self._tracker is None:
                from automadin.services.falling_target_session import tracker_from_profile
                self._tracker = tracker_from_profile(self._profile(require_name=False), frame.shape)
        except (ValueError, ImportError) as exc:
            self._show_frame(frame)
            self._status.setText(str(exc))
            return
        tracker, generation, image, cadence = self._tracker, self._generation, frame, self._cadence

        def evaluate():
            result, message = tracker.evaluate(image, timestamp, cadence)
            return (generation, image, result, message, list(tracker.history), tracker.bounds,
                    timestamp, sequence, stream_generation)

        self._future = self._executor.submit(evaluate)

    def _clear_overlay(self):
        self._point_deadline = None
        if self._frame is not None:
            self._show_frame(self._frame)

    def _show_frame(self, frame, result=None, point=None):
        self._frame = frame
        self._overlay_result, self._overlay_point = result, point
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        image = QImage(rgb.data, w, h, rgb.strides[0], QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(image)
        painter = QPainter(pixmap)
        if self._region:
            x1, y1, x2, y2 = self._region
            painter.setPen(QPen(QColor(TARGET_OVERLAY["playfield"]), 2))
            painter.drawRect(QRect(round(x1*w), round(y1*h), round((x2-x1)*w), round((y2-y1)*h)))
        if self._frozen and self._examples:
            x1, y1, x2, y2 = self._examples[0].target_box
            painter.setPen(QPen(QColor(TARGET_OVERLAY["candidate"]), 2))
            painter.drawRect(QRect(round(x1*w), round(y1*h), round((x2-x1)*w), round((y2-y1)*h)))
        if result is not None:
            x, y, tw, th, confirmed = result
            painter.setPen(QPen(QColor(TARGET_OVERLAY["following" if confirmed else "candidate"]), 2))
            painter.drawRect(QRect(round(x-tw/2), round(y-th/2), round(tw), round(th)))
        if point is not None:
            x, y = map(round, point)
            painter.setPen(QPen(QColor(TARGET_OVERLAY["aim"]), 3))
            painter.drawEllipse(x - 6, y - 6, 12, 12)
            painter.drawLine(x - 10, y, x + 10, y)
            painter.drawLine(x, y - 10, x, y + 10)
        painter.end()
        self._image.set_screenshot_pixmap(pixmap)
