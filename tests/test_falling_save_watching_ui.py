import os
import time
from types import SimpleNamespace
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QRect, QTimer
from PySide6.QtWidgets import QApplication, QComboBox, QMessageBox, QPushButton

from automadin.engine.session import DeviceSessionService
from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.services.database import DatabaseService
from automadin.ui.flow_editor.editor_view import FlowEditorView
from automadin.ui.management.management_view import ManagementView
from automadin.ui.visual_target_profile_dialog import VisualTargetProfileDialog


@pytest.mark.parametrize("host", ["management", "flow"])
def test_keep_watching_persists_renames_and_close_discards_later_edits(host, tmp_path, monkeypatch):
    from automadin.services import falling_target_session

    app = QApplication.instance() or QApplication([])
    db = DatabaseService(str(tmp_path / "profiles.db"))
    db.save_visual_target_profile(VisualTargetProfile(profile_id=str(uuid4()), name="Taken"))
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: warnings.append(True))
    frame = np.random.default_rng(4).integers(0, 256, (960, 540, 3), dtype=np.uint8)
    class Stream:
        def __init__(self, *_args):
            self.closed = False
        def start(self):
            pass
        def snapshot(self):
            return 1, (1, time.monotonic(), frame)
        def close(self):
            self.closed = True
    monkeypatch.setattr(falling_target_session, "FallingTargetSession", Stream)
    data = {"adb_path": "adb", "device_id": "synthetic"}
    session = SimpleNamespace(get_data=lambda _: data)
    selector = SimpleNamespace(get_selected_session=lambda: session)
    view = ManagementView(db, device_selector=selector) if host == "management" else FlowEditorView(db, DeviceSessionService(), device_selector=selector)
    command = None
    if host == "flow":
        command = view._make_command("click_visual_target")
        view._flow.commands = [command]
        view._rebuild_cards()
        view.resource_saved.connect(view.on_resource_saved)
    seen = []

    def interact():
        dialog = QApplication.activeModalWidget()
        assert isinstance(dialog, VisualTargetProfileDialog)
        editor = dialog._falling_editor
        editor._toggle_stream()
        stream = editor._session
        editor._poll()
        editor._toggle_freeze()
        editor._begin_selection("playfield")
        editor._selected(QRect(50, 100, 400, 700))
        editor._begin_selection("target")
        editor._selected(QRect(100, 200, 50, 50))
        editor._name.setText("Taken")
        editor._keep.click()
        assert warnings and not dialog.persisted
        assert "Not saved" in editor._save_status.text()
        if command is not None:
            assert not command.params.get("target_profile")
        editor._name.setText("First")
        editor._keep.click()
        assert editor._session is stream and not stream.closed and not editor._frozen
        saved = db.load_visual_target_profile("First")
        assert saved is not None and dialog.persisted
        assert editor._save_status.text() == "Saved"
        assert editor._existing.profile_id == saved.profile_id
        if command is not None:
            assert command.params["target_profile"] == saved.profile_id
            assert command.params["preview_only"] is True
        editor._name.setText("Taken")
        editor._keep.click()
        assert db.load_visual_target_profile("First").profile_id == saved.profile_id
        assert editor._existing.profile_id == saved.profile_id
        editor._name.setText("Renamed")
        editor._keep.click()
        renamed = db.load_visual_target_profile("Renamed")
        assert renamed.profile_id == saved.profile_id
        assert db.load_visual_target_profile("First") is None
        editor._name.setText("Unsaved")
        assert editor._save_status.text() == "Changes not saved"
        seen.append(saved.profile_id)
        editor._cancel.click()
        assert stream.closed

    try:
        QTimer.singleShot(0, interact)
        if host == "management":
            view._visual_targets_panel._import_btn.click()
        else:
            card = view._card_by_step_id[command.step_id]
            card.findChild(QPushButton, "visualTargetProfileEditorButton").click()
        app.processEvents()
        assert len(seen) == 1
        assert db.load_visual_target_profile("Unsaved") is None
        assert db.load_visual_target_profile("Renamed").profile_id == seen[0]
        assert len(db.list_visual_target_profiles()) == 2
        if command is not None:
            assert command.params["target_profile"] == seen[0]
            card = view._card_by_step_id[command.step_id]
            picker = card.findChild(QPushButton, "visualTargetProfileEditorButton").parentWidget().findChild(QComboBox)
            assert picker.currentData() == seen[0]
    finally:
        view.deleteLater()
        db.close()
