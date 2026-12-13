import os
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from automadin.services.database import DatabaseService
from automadin.ui.visual_target_profile_dialog import VisualTargetProfileDialog


def test_falling_editor_synthetic_save_and_reopen(tmp_path, monkeypatch):
    from automadin.services import falling_target_session
    from automadin.ui.falling_target_editor import FallingTargetEditor

    app = QApplication.instance() or QApplication([])
    frame = np.random.default_rng(9).integers(0, 256, (960, 540, 3), dtype=np.uint8)
    class Stream:
        def __init__(self, adb, serial):
            assert (adb, serial) == ("adb", "device")
            self.closed = False
        def start(self):
            pass
        def latest(self):
            return 1, 1.0, frame
        def snapshot(self):
            return 1, self.latest()
        def close(self):
            self.closed = True
    monkeypatch.setattr(falling_target_session, "FallingTargetSession", Stream)
    session = SimpleNamespace(get_data=lambda key: {"adb_path": "adb", "device_id": "device"})
    data = session.get_data("adb_data")
    session.get_data = lambda key: data
    selector = SimpleNamespace(get_selected_session=lambda: session)
    editor = FallingTargetEditor(selector)
    editor._toggle_stream()
    stream = editor._session
    editor._poll()
    editor._toggle_freeze()
    editor._begin_selection("playfield")
    editor._selected(QRect(50, 100, 400, 700))
    editor._begin_selection("target")
    editor._selected(QRect(100, 200, 50, 50))
    editor._name.setText("Synthetic falling")
    saved = []
    editor.saved.connect(saved.append)
    editor._save()
    assert len(saved) == 1
    editor.shutdown()
    assert stream.closed
    db = DatabaseService(str(tmp_path / "synthetic.db"))
    try:
        db.save_visual_target_profile(saved[0])
        loaded = db.load_visual_target_profile_by_id(saved[0].profile_id)
        dialog = VisualTargetProfileDialog(existing=loaded)
        assert dialog._falling_editor is not None
        assert dialog._falling_editor._name.text() == "Synthetic falling"
        assert dialog._falling_editor._region == saved[0].search_policy["region"]
        assert dialog._falling_editor._examples == saved[0].positive_examples
        dialog._falling_editor._save()
        assert dialog.draft.profile.profile_id == saved[0].profile_id
        assert dialog.draft.profile.recognition_mode == "falling_v1"
    finally:
        db.close()
    assert app is not None


def test_preview_uses_shared_tracker_and_closes_on_session_change(monkeypatch):
    from automadin.services import falling_target_session
    from automadin.ui.falling_target_editor import FallingTargetEditor

    app = QApplication.instance() or QApplication([])
    frame = np.random.default_rng(1).integers(0, 256, (960, 540, 3), dtype=np.uint8)
    class Stream:
        def __init__(self, *_args):
            self.sequence = 0
            self.closed = False
        def start(self):
            pass
        def latest(self):
            self.sequence += 1
            return self.sequence, time.monotonic(), frame
        def snapshot(self):
            return 1, self.latest()
        def device_point(self, point, **_kwargs):
            return point
        def close(self):
            self.closed = True
    calls = []
    class Tracker:
        history = []
        bounds = (50, 100, 450, 800)
        def evaluate(self, image, stamp, cadence):
            calls.append((image.shape, stamp, cadence))
            return (125, 225, 50, 50, True), "Following"
    monkeypatch.setattr(falling_target_session, "FallingTargetSession", Stream)
    monkeypatch.setattr(falling_target_session, "tracker_from_profile", lambda *_: Tracker())
    data = {"adb_path": "adb", "device_id": "device"}
    session = SimpleNamespace(get_data=lambda _: data)
    selector = SimpleNamespace(get_selected_session=lambda: session)
    editor = FallingTargetEditor(selector)
    editor._toggle_stream()
    stream = editor._session
    editor._poll()
    editor._toggle_freeze()
    editor._begin_selection("playfield")
    editor._selected(QRect(50, 100, 400, 700))
    editor._begin_selection("target")
    editor._selected(QRect(100, 200, 50, 50))
    editor._name.setText("Preview")
    editor._poll()
    deadline = time.monotonic() + 2
    while editor._future is not None and not editor._future.done() and time.monotonic() < deadline:
        app.processEvents()
    editor._poll()
    assert calls and calls[0][0] == frame.shape
    assert editor._status.text().startswith("Following")
    selector.get_selected_session = lambda: None
    editor._poll()
    assert stream.closed
    assert "session changed" in editor._status.text()
    editor.shutdown()
