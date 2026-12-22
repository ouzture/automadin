"""Compact run controls anchored to a Windows desktop target."""

from __future__ import annotations

import ctypes
import json
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from automadin.execution.handlers.registry import load_command_types
from automadin.execution.runner import FlowRunWorker, RunnerService
from automadin.models.device import AndroidDevice, WindowsDevice
from automadin.models.run_config import RunStatus
from automadin.services.database import DatabaseService
from automadin.ui.theme import COLORS

_ACTIVE = {
    RunStatus.RUNNING,
    RunStatus.PAUSING,
    RunStatus.PAUSED,
    RunStatus.STOPPING,
    RunStatus.REQUIRES_ATTENTION,
}
_CORNERS = {
    "Top left": (0.0, 0.0),
    "Top right": (1.0, 0.0),
    "Bottom left": (0.0, 1.0),
    "Bottom right": (1.0, 1.0),
}
_OVERLAY_FLAGS = (
    Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowDoesNotAcceptFocus
)


@dataclass
class _Preferences:
    enabled: bool = True
    step: bool = True
    logs: bool = False
    controls: bool = False
    x: float = 0.0
    y: float = 1.0

    @classmethod
    def from_setting(cls, value: str | None) -> _Preferences:
        prefs = cls()
        try:
            data = json.loads(value or "{}")
        except ValueError:
            return prefs
        if not isinstance(data, dict):
            return prefs
        for name in ("enabled", "step", "logs", "controls"):
            if isinstance(data.get(name), bool):
                setattr(prefs, name, data[name])
        for name in ("x", "y"):
            value = data.get(name)
            if type(value) in (float, int) and 0 <= value <= 1:
                setattr(prefs, name, value)
        return prefs


def _session_window(worker: FlowRunWorker) -> tuple[int, int] | None:
    session = worker.ctx.session
    if isinstance(session.device, WindowsDevice):
        data = session.get_data("windows_data")
        if isinstance(data, dict) and data.get("hwnd"):
            return int(data["hwnd"]), 0
    if isinstance(session.device, AndroidDevice) and session.device.provider_id == "mumu":
        data = session.get_data("adb_data")
        if isinstance(data, dict) and data.get("window_handle") and data.get("window_pid"):
            return int(data["window_handle"]), int(data["window_pid"])
    return None


class _RunOverlay(QFrame):
    def __init__(self, run: _ObservedRun) -> None:
        super().__init__(None, _OVERLAY_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setObjectName("targetRunOverlay")
        self.setStyleSheet(
            f"#targetRunOverlay {{ background: {COLORS['bg_surface']}; "
            f"border: 1px solid {COLORS['border']}; border-radius: 6px; }}"
            f"QLabel {{ color: {COLORS['text_primary']}; background: transparent; }}"
        )
        self._run = run
        self._movable = False
        self.drag_origin: QPoint | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 4, 5, 4)
        layout.setSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(6)
        layout.addLayout(row)
        self._status = self._label("●")
        row.addWidget(self._status)
        self._name = self._label()
        self._name.setStyleSheet("font-weight: 600")
        row.addWidget(self._name)
        self._step = self._label()
        row.addWidget(self._step)

        # Win32 routes input through the entire layered text window. The buttons
        # have their own owned window, aligned with the space reserved for them.
        self._button_space = QWidget()
        row.addWidget(self._button_space)
        self._control_window = QFrame(None, _OVERLAY_FLAGS)
        self.destroyed.connect(self._control_window.deleteLater)
        self._control_window.setObjectName("targetRunOverlayControls")
        self._control_window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._control_window.setStyleSheet(
            f"#targetRunOverlayControls {{ background: {COLORS['bg_surface']}; border: 0; }}"
            f"QToolButton {{ color: {COLORS['text_primary']}; "
            f"background: {COLORS['bg_elevated']}; border: 0; "
            "border-radius: 3px; padding: 2px 5px; }"
        )
        buttons = QHBoxLayout(self._control_window)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(6)
        self._pause = self._button("Pause", run.pause_or_resume)
        self._stop = self._button("Stop", run.worker.request_stop)
        self._stop.setStyleSheet(f"color: {COLORS['status_error']}")
        buttons.addWidget(self._pause)
        buttons.addWidget(self._stop)
        self._options = self._button("⋯", self._show_options)
        self._options.setAccessibleName("Overlay options")
        buttons.addWidget(self._options)
        self._logs = [self._label(), self._label()]
        for label in self._logs:
            label.setStyleSheet(f"color: {COLORS['text_secondary']}")
            layout.addWidget(label)

    def _label(self, text: str = "") -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        return label

    def _button(self, text, callback) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(callback)
        return button

    @staticmethod
    def _elide(label: QLabel, text: str, width: int) -> None:
        label.setText(label.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, width))
        label.setToolTip(text)

    def update_content(self) -> None:
        run = self._run
        prefs = run.prefs
        status = run.worker.status
        color = COLORS["status_success" if status is RunStatus.RUNNING else "status_warning"]
        self._status.setStyleSheet(f"color: {color}")
        self._status.setToolTip(status.value.title())
        self._elide(self._name, run.worker.run_display_name, 135)
        self._elide(self._step, f"·  {run.step}", 155)
        self._step.setVisible(prefs.step and bool(run.step))
        self._pause.setVisible(prefs.controls)
        self._stop.setVisible(prefs.controls)
        self._pause.setText("Resume" if status is RunStatus.PAUSED else "Pause")
        self._pause.setEnabled(status in (RunStatus.RUNNING, RunStatus.PAUSED))
        self._stop.setEnabled(status in _ACTIVE and status is not RunStatus.STOPPING)
        for index, label in enumerate(self._logs):
            text = run.logs[index] if index < len(run.logs) else ""
            self._elide(label, text, 290)
            label.setVisible(prefs.logs and bool(text))
        size = self._control_window.sizeHint()
        self._control_window.setFixedSize(size)
        self._button_space.setFixedSize(size)
        self.adjustSize()

    def position_controls(self, x: int, y: int) -> None:
        import win32con
        import win32gui

        ratio = self.devicePixelRatioF()
        x += round(self._button_space.x() * ratio)
        y += round(self._button_space.y() * ratio)
        controls = int(self._control_window.winId())
        if win32gui.GetWindowRect(controls)[:2] != (x, y):
            win32gui.SetWindowPos(
                controls,
                0,
                x,
                y,
                0,
                0,
                win32con.SWP_NOACTIVATE | win32con.SWP_NOSIZE | win32con.SWP_NOZORDER,
            )
        if not self._control_window.isVisible():
            self._run.owner.set_window_owner(controls, int(self.winId()))
            self._control_window.show()
            self._run.owner.set_window_owner(controls, int(self.winId()))

    def hideEvent(self, event) -> None:
        self._control_window.hide()
        self._set_movable(False)
        super().hideEvent(event)

    def _show_options(self) -> None:
        menu = QMenu(self._control_window)
        for field in ("step", "logs", "controls"):
            action = menu.addAction(field.title())
            action.setCheckable(True)
            action.setChecked(getattr(self._run.prefs, field))
            action.toggled.connect(lambda value, field=field: self._run.set_option(field, value))
        menu.addSeparator()
        menu.addAction(
            "Cancel move" if self._movable else "Move overlay",
            lambda: self._set_movable(not self._movable),
        )
        corners = menu.addMenu("Pin to corner")
        for name, (x, y) in _CORNERS.items():
            corners.addAction(name, lambda x=x, y=y: self._pin_at(x, y))
        worker = self._run.worker
        setups = self._run.owner.target_setups(worker)
        if setups:
            menu.addSeparator()
            switch = menu.addMenu("Switch run setup")
            switch.setEnabled(worker.status in (RunStatus.RUNNING, RunStatus.PAUSED))
            for setup_id, name in setups:
                action = switch.addAction(name.replace("&", "&&"))
                if setup_id == worker.run_setup_id:
                    action.setCheckable(True)
                    action.setChecked(True)
                    action.setEnabled(False)
                else:
                    action.triggered.connect(
                        lambda _checked=False, setup_id=setup_id: self._run.owner.switch_setup(
                            worker, setup_id
                        )
                    )
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self._options.mapToGlobal(QPoint(0, self._options.height())))

    def _pin_at(self, x: float, y: float) -> None:
        self._set_movable(False)
        self._run.place(x, y)

    def _set_movable(self, movable: bool) -> None:
        if movable == self._movable:
            return
        self._set_text_input_transparent(not movable)
        self._movable = movable
        if movable:
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.drag_origin = None
            self.unsetCursor()

    def _set_text_input_transparent(self, transparent: bool) -> None:
        import win32con
        import win32gui

        # Keep the existing HWND and native ownership when entering move mode.
        hwnd = self.effectiveWinId()
        if hwnd and win32gui.IsWindow(hwnd):
            style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            flags = style | win32con.WS_EX_LAYERED
            if transparent:
                flags |= win32con.WS_EX_TRANSPARENT
            else:
                flags &= ~win32con.WS_EX_TRANSPARENT
            if flags != style:
                win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, flags)
            if not (style & win32con.WS_EX_LAYERED):
                win32gui.SetLayeredWindowAttributes(hwnd, 0, 255, win32con.LWA_ALPHA)

    def mousePressEvent(self, event) -> None:
        if self._movable and event.button() == Qt.MouseButton.LeftButton:
            self.drag_origin = event.position().toPoint()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self.drag_origin is None or event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        self._run.refresh(dragging=True)
        self._set_movable(False)
        self._run.save()
        event.accept()


class _ObservedRun(QObject):
    def __init__(self, worker: FlowRunWorker, owner: RunOverlayController, key: str) -> None:
        super().__init__(owner)
        self.worker = worker
        self.owner = owner
        self.key = key
        self.prefs = _Preferences.from_setting(owner.db.get_app_setting(key))
        self.logs: deque[str] = deque(maxlen=2)
        self._steps: list[tuple[str, str]] = []
        self.view: _RunOverlay | None = None
        self._binding: tuple[int, int] | None = None
        self._window_pid = 0
        self._native_view = 0
        self._dirty = True
        worker.log_message.connect(self._log)
        worker.step_started.connect(self._step_started)
        worker.step_ended.connect(self._step_ended)
        worker.status_changed.connect(self._status_changed)

    @property
    def step(self) -> str:
        return self._steps[-1][1] if self._steps else ""

    @Slot(str)
    def _log(self, message: str) -> None:
        for line in message.splitlines():
            if line.strip():
                self.logs.append(line.strip())
        self._dirty = True

    @Slot(str, str)
    def _step_started(self, command_id: str, step_id: str) -> None:
        label = self.owner.names.get(command_id, command_id.replace("_", " "))
        self._steps.append((step_id, label))
        self._dirty = True

    @Slot(str, str)
    def _step_ended(self, _command_id: str, step_id: str) -> None:
        if self._steps and self._steps[-1][0] == step_id:
            self._steps.pop()
        self._dirty = True

    @Slot(str)
    def _status_changed(self, _status: str) -> None:
        self._dirty = True
        if self.view is not None and self.worker.status not in _ACTIVE:
            self.view.hide()

    def pause_or_resume(self) -> None:
        if self.worker.status is RunStatus.PAUSED:
            self.worker.request_resume()
        elif self.worker.status is RunStatus.RUNNING:
            self.worker.request_pause()

    def save(self) -> None:
        self.owner.db.set_app_setting(self.key, json.dumps(asdict(self.prefs)))

    def set_option(self, field: str, value: bool) -> None:
        setattr(self.prefs, field, value)
        self._dirty = True
        self.save()
        self.refresh()

    def place(self, x: float, y: float) -> None:
        self.prefs.x, self.prefs.y = x, y
        self.save()
        self.refresh()

    def clear_view(self) -> None:
        if self.view is not None:
            self.view.hide()
            self.view.deleteLater()
            self.view = None
        self._native_view = 0

    def refresh(self, *, dragging: bool = False) -> None:
        import pywintypes
        import win32con
        import win32gui
        import win32process

        try:
            binding = _session_window(self.worker) if self.worker.status in _ACTIVE else None
            if binding != self._binding:
                self.clear_view()
                self._binding = binding
                self._window_pid = 0
            if not self.prefs.enabled or not binding:
                self.clear_view()
                return
            hwnd, expected_pid = binding
            if not win32gui.IsWindow(hwnd):
                self.clear_view()
                return
            actual_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if not self._window_pid:
                self._window_pid = actual_pid
            if not actual_pid or actual_pid != (expected_pid or self._window_pid):
                self.clear_view()
                return
            if win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
                if self.view is not None:
                    self.view.hide()
                return

            if self.view is None:
                self.view = _RunOverlay(self)
                self.destroyed.connect(self.view.deleteLater)
                self._native_view = int(self.view.winId())
                self.owner.set_window_owner(self._native_view, hwnd)
                self._dirty = True
            view = self.view
            if self._dirty:
                view.update_content()
                self._dirty = False

            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            left, top = win32gui.ClientToScreen(hwnd, (left, top))
            right, bottom = win32gui.ClientToScreen(hwnd, (right, bottom))
            x0, y0, _, _ = win32gui.GetWindowRect(self._native_view)
            ratio = view.devicePixelRatioF()
            margin = round(8 * ratio)
            left, top = left + margin, top + margin
            span_x = right - left - margin - round(view.width() * ratio)
            span_y = bottom - top - margin - round(view.height() * ratio)
            if span_x < 0 or span_y < 0:
                view.hide()
                return
            if view.drag_origin is not None or dragging:
                cursor_x, cursor_y = win32gui.GetCursorPos()
                origin = view.drag_origin or QPoint()
                self.prefs.x = min(
                    1.0, max(0.0, (cursor_x - origin.x() * ratio - left) / max(1, span_x))
                )
                self.prefs.y = min(
                    1.0, max(0.0, (cursor_y - origin.y() * ratio - top) / max(1, span_y))
                )
            x = left + round(span_x * self.prefs.x)
            y = top + round(span_y * self.prefs.y)
            if (x, y) != (x0, y0):
                win32gui.SetWindowPos(
                    self._native_view,
                    0,
                    x,
                    y,
                    0,
                    0,
                    win32con.SWP_NOACTIVATE | win32con.SWP_NOSIZE | win32con.SWP_NOZORDER,
                )
            if not view.isVisible():
                view._set_text_input_transparent(True)
                view.show()
                # Qt can reset the owner while showing a tool window.
                self.owner.set_window_owner(self._native_view, hwnd)
                view._set_text_input_transparent(True)
            view.position_controls(x, y)
        except (OSError, pywintypes.error):
            # The target can close between any two native calls.
            self.clear_view()


class RunOverlayController(QObject):
    def __init__(
        self,
        db: DatabaseService,
        runner: RunnerService,
        parent: QWidget,
        *,
        target_setups: Callable[[FlowRunWorker], list[tuple[int, str]]],
        switch_setup: Callable[[FlowRunWorker, int], None],
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.target_setups = target_setups
        self.switch_setup = switch_setup
        self._runner = runner
        self._runs: dict[str, _ObservedRun] = {}
        self.names = {name: meta["label"] for name, meta in load_command_types().items()}
        self._timer = QTimer(self, interval=120)
        self._timer.timeout.connect(self._refresh)
        runner.run_registered.connect(self._register)
        runner.run_removed.connect(self._remove)

        set_owner = ctypes.windll.user32.SetWindowLongPtrW
        set_owner.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        set_owner.restype = ctypes.c_ssize_t
        self._set_owner = set_owner

    def set_window_owner(self, overlay: int, owner: int) -> None:
        import win32con
        import win32gui

        self._set_owner(overlay, -8, owner)  # GWLP_HWNDPARENT sets the owner of a popup.
        if win32gui.GetWindow(overlay, win32con.GW_OWNER) != owner:
            raise OSError("Could not attach the run overlay to its target window")

    @Slot(str, object)
    def _register(self, run_id: str, worker: FlowRunWorker) -> None:
        if not isinstance(worker, FlowRunWorker):
            return
        device = worker.ctx.session.device
        if not isinstance(device, WindowsDevice) and not (
            isinstance(device, AndroidDevice) and device.provider_id == "mumu"
        ):
            return
        if worker.run_setup_id is not None:
            key = f"run_overlay.setup.{worker.run_setup_id}"
        elif isinstance(device, WindowsDevice):
            key = f"run_overlay.window.{device.executable_path}|{device.title}"
        else:
            key = f"run_overlay.device.{device.id}"
        self._runs[run_id] = _ObservedRun(worker, self, key)
        self._timer.start()

    def _refresh(self) -> None:
        for run_id, run in tuple(self._runs.items()):
            if run.worker.isFinished() or self._runner.get_worker(run_id) is not run.worker:
                self._remove(run_id)
            else:
                run.refresh()

    @Slot(str)
    def _remove(self, run_id: str) -> None:
        run = self._runs.pop(run_id, None)
        if run is not None:
            run.clear_view()
            run.deleteLater()
        if not self._runs:
            self._timer.stop()

    def supports(self, run_id: str) -> bool:
        return run_id in self._runs

    def toggle(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is not None:
            run.set_option("enabled", not run.prefs.enabled)
