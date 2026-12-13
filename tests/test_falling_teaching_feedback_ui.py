import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from automadin.ui import falling_target_editor
from automadin.ui.falling_target_editor import FallingTargetEditor


@pytest.mark.parametrize("order", [("target", "playfield"), ("playfield", "target")])
def test_unnamed_auto_preview_and_shared_projection(order, monkeypatch):
    from automadin.services import falling_target_session

    app = QApplication.instance() or QApplication([])
    frame = np.random.default_rng(3).integers(0, 256, (960, 540, 3), dtype=np.uint8)
    clock = [100.2]
    monkeypatch.setattr(falling_target_editor, "monotonic", lambda: clock[0])
    class Stream:
        def __init__(self, *_):
            self.sequence = 1
            self.generation = 1
            self.closed = False
        def start(self):
            pass
        def snapshot(self):
            return self.generation, (self.sequence, clock[0], frame)
        def device_point(self, point, **kwargs):
            assert kwargs["generation"] == self.generation
            return point
        def close(self):
            self.closed = True
    class Tracker:
        bounds = (50, 100, 450, 800)
        history = [(100.0, 125, 220), (100.1, 125, 221), (100.2, 125, 222)]
        result = (125, 222, 50, 50, True)
        def evaluate(self, _frame, _timestamp, _cadence):
            return self.result, "Following" if self.result else "Searching"
    tracker = Tracker()
    monkeypatch.setattr(falling_target_session, "FallingTargetSession", Stream)
    monkeypatch.setattr(falling_target_session, "tracker_from_profile", lambda *_: tracker)
    data = {"adb_path": "adb", "device_id": "synthetic"}
    session = SimpleNamespace(get_data=lambda _: data)
    selector = SimpleNamespace(get_selected_session=lambda: session)
    editor = FallingTargetEditor(selector)
    try:
        editor._toggle_stream()
        stream = editor._session
        editor._poll()
        editor._toggle_freeze()
        for selection in order:
            editor._begin_selection(selection)
            editor._selected(QRect(100, 200, 50, 50) if selection == "target" else QRect(50, 100, 400, 700))
        assert not editor._frozen
        assert not editor._name.text()
        editor._save()
        assert "name" in editor._status.text().lower()
        stream.sequence += 1
        editor._poll()
        editor._future.result(timeout=2)
        editor._poll()
        assert editor._overlay_result[4]
        assert editor._overlay_point == pytest.approx((125, 224))
        # A rejected projection must retain recognition but remove the marker.
        tracker.history = [(100.0, 125, 220), (100.1, 125, 250), (100.2, 125, 280)]
        stream.sequence += 1
        editor._poll()
        editor._future.result(timeout=2)
        editor._poll()
        assert editor._overlay_result[4] and editor._overlay_point is None
        assert "no projected point" in editor._status.text()
        tracker.result = (125, 222, 50, 50, False)
        stream.sequence += 1
        editor._poll()
        editor._future.result(timeout=2)
        editor._poll()
        assert not editor._overlay_result[4] and editor._overlay_point is None
        tracker.result = None
        stream.sequence += 1
        editor._poll()
        editor._future.result(timeout=2)
        editor._poll()
        assert editor._overlay_result is None and editor._overlay_point is None
        editor._show_frame(frame, (125, 222, 50, 50, True), (125, 224))
        stream.generation += 1
        editor._poll()
        assert editor._overlay_point is None
        editor._show_frame(frame, (125, 222, 50, 50, True), (125, 224))
        editor._stop_stream()
        assert editor._overlay_point is None and stream.closed
    finally:
        editor.shutdown()
    assert app is not None
