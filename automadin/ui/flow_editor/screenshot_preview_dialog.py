"""Read-only screenshot preview and drag-to-select crop editor."""

from PySide6.QtCore import QRect, QTimer, Qt, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from automadin.services.screen_capture import CaptureFrame, capture_source_matches_session
from automadin.services.screenshot_export import REGION_FIELDS, next_screenshot_path, screenshot_box
from automadin.ui.capture_controller import CaptureBusyError, CaptureStartError
from automadin.ui.widgets.interactive_screenshot import InteractiveScreenshotWidget


class ScreenshotPreviewDialog(QDialog):
    def __init__(self, command, *, device_selector, capture_controller, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Screenshot Preview")
        self.resize(1000, 740)
        self._params = dict(command.params)
        self._selector = device_selector
        self._controller = capture_controller
        self._operation = None
        self._closed = False
        self._source_pixmap = None
        self.region_params = {}

        layout = QVBoxLayout(self)
        self._status = QLabel("Capture a connected target and drag around the area to save.")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._filename = QLabel()
        self._filename.setTextFormat(Qt.TextFormat.PlainText)
        self._filename.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._filename.setWordWrap(True)
        layout.addWidget(self._filename)
        images = QHBoxLayout()
        self._source = InteractiveScreenshotWidget()
        self._source.set_crop_requires_shift(False)
        self._source.crop_selected.connect(self._select_region)
        images.addWidget(self._source, 2)
        self._crop = InteractiveScreenshotWidget()
        self._crop.hide()
        images.addWidget(self._crop, 1)
        layout.addLayout(images, 1)

        actions = QHBoxLayout()
        self._capture = QPushButton("Capture again")
        self._capture.clicked.connect(self._start_capture)
        actions.addWidget(self._capture)
        actions.addStretch()
        self._use_region = QPushButton("Use selected region")
        self._use_region.setEnabled(False)
        self._use_region.clicked.connect(self.accept)
        actions.addWidget(self._use_region)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        actions.addWidget(close)
        layout.addLayout(actions)

        capture_controller.capture_succeeded.connect(self._capture_succeeded)
        capture_controller.capture_failed.connect(self._capture_failed)
        capture_controller.capture_finished.connect(self._capture_finished)
        QTimer.singleShot(0, self._start_capture)

    def _update_filename(self, device):
        save = self._params.get("save_to_disk")
        if save is not True:
            self._filename.setText("Enable Save to Disk to preview a filename." if not save
                                   else "The filename depends on the Save to Disk value at run time.")
            return
        try:
            path = next_screenshot_path(self._params, device)
        except (OSError, ValueError) as exc:
            self._filename.setText(str(exc))
        else:
            self._filename.setText(f"Filename preview: {path}")

    def _start_capture(self):
        if self._closed or self._operation is not None:
            return
        session = self._selector.get_selected_session()
        self._update_filename(session.device if session is not None else None)
        if session is None:
            self._status.setText("Connect to a target to capture a preview.")
            return
        try:
            self._operation = self._controller.capture_session(session)
        except (CaptureBusyError, CaptureStartError) as exc:
            self._status.setText(str(exc))
            return
        self._capture.setEnabled(False)
        self._source.setEnabled(False)
        self._use_region.setEnabled(False)
        self._status.setText("Capturing the selected target…")

    @Slot(str, object)
    def _capture_succeeded(self, operation_id, frame):
        if operation_id != self._operation:
            return
        session = self._selector.get_selected_session()
        if (not isinstance(frame, CaptureFrame) or session is None
                or not capture_source_matches_session(frame.source, session)):
            self._status.setText("The target changed during capture. Capture again.")
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(frame.png_bytes):
            self._status.setText("The target returned an unreadable screenshot.")
            return
        self._source_pixmap = pixmap
        self._source.set_screenshot_pixmap(pixmap)
        self._crop.hide()
        self.region_params = {}
        self._status.setText("Drag around the area you want to save.")
        if self._params.get("capture_mode") == "region":
            try:
                box = screenshot_box(self._params, (pixmap.width(), pixmap.height()))
            except ValueError:
                return
            self._select_region(QRect(box.left, box.top, box.width, box.height))

    @Slot(QRect)
    def _select_region(self, rect):
        if self._source_pixmap is None:
            return
        width, height = self._source_pixmap.width(), self._source_pixmap.height()
        rect = rect.intersected(QRect(0, 0, width, height))
        if rect.isEmpty():
            return
        points = (rect.x() / width, rect.y() / height,
                  (rect.x() + rect.width()) / width, (rect.y() + rect.height()) / height)
        self.region_params = {"capture_mode": "region",
                              **dict(zip(REGION_FIELDS, (round(value * 100, 4) for value in points)))}
        self._params.update(self.region_params)
        self._source.set_crop_selection_original(rect)
        self._crop.show()
        self._crop.set_screenshot_pixmap(self._source_pixmap.copy(rect))
        self._status.setText(f"Selected crop · {rect.width()} × {rect.height()} pixels")
        self._use_region.setEnabled(True)

    @Slot(str, str)
    def _capture_failed(self, operation_id, message):
        if operation_id == self._operation:
            self._status.setText(message)

    @Slot(str)
    def _capture_finished(self, operation_id):
        if operation_id == self._operation:
            self._operation = None
            self._capture.setEnabled(True)
            self._source.setEnabled(True)

    def done(self, result):
        self._closed = True
        operation, self._operation = self._operation, None
        if operation is not None and self._controller.is_operation_active(operation):
            self._controller.cancel(operation)
        super().done(result)
