"""Live read-only view of an isolated route preview operation."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from automadin.ui.widgets.interactive_screenshot import InteractiveScreenshotWidget


class LiveRoutePreviewDialog(QDialog):
    def __init__(self, controller, operation_id, context, parent=None):
        super().__init__(parent)
        self.operation_id = operation_id
        self._controller = controller
        self._context = context
        self._shown_frame = None
        self.setWindowTitle("Live Route Preview")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        self._status = QLabel("Waiting for a screen frame…")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        legend = QLabel("Yellow: start and route · Cyan: pass-through target · "
                        "Green: destination region and matches · Magenta cross: where the rule would click")
        legend.setWordWrap(True)
        layout.addWidget(legend)
        self._image = InteractiveScreenshotWidget()
        layout.addWidget(self._image, 1)

        footer = QHBoxLayout()
        self._last_route = QLabel("Preview is read-only.")
        self._last_route.setWordWrap(True)
        footer.addWidget(self._last_route, 1)
        self._stop = QPushButton("Stop preview")
        self._stop.clicked.connect(self._request_stop)
        footer.addWidget(self._stop)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        controls.rejected.connect(self.reject)
        footer.addWidget(controls)
        layout.addLayout(footer)
        self.resize(900, 800)

        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()
        self.finished.connect(self._close_preview)
        controller.cancelled.connect(self._cancelled)
        controller.succeeded.connect(self._completed)
        controller.failed.connect(self._failed)

    def _refresh(self):
        frame = self._context.route_preview_frame
        if frame is None or frame is self._shown_frame:
            return
        png, status, destination = frame
        pixmap = QPixmap()
        if pixmap.loadFromData(png):
            self._image.set_screenshot_pixmap(pixmap)
        self._status.setText(status)
        if destination:
            self._last_route.setText(f"Last route found: {destination}")
        self._shown_frame = frame

    def _request_stop(self):
        if self._controller.cancel(self.operation_id):
            self._timer.stop()
            self._stop.setEnabled(False)
            self._status.setText("Stopping preview…")

    def _close_preview(self, _result):
        self._timer.stop()
        self._controller.cancel(self.operation_id)

    def _finish(self, operation_id, status):
        if operation_id == self.operation_id:
            self._timer.stop()
            self._stop.setEnabled(False)
            self._status.setText(status)

    def _cancelled(self, operation_id, _step_id):
        self._finish(operation_id, "Preview stopped.")

    def _completed(self, operation_id, _step_id):
        self._finish(operation_id, "Preview finished.")

    def _failed(self, operation_id, _step_id, message):
        self._finish(operation_id, message)
