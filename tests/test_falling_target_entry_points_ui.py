import os
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication, QComboBox, QPushButton, QWidget

from automadin.engine.session import DeviceSessionService
from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.services.database import DatabaseService
from automadin.ui.flow_editor.editor_view import FlowEditorView
from automadin.ui.management.management_view import ManagementView
from automadin.ui.visual_target_profile_dialog import VisualTargetProfileDialog


def _teach(dialog):
    editor = dialog._falling_editor
    assert editor is not None
    editor._frame = np.random.default_rng(2).integers(0, 256, (960, 540, 3), dtype=np.uint8)
    editor._frozen = True
    editor._begin_selection("playfield")
    editor._selected(QRect(50, 100, 400, 700))
    editor._begin_selection("target")
    editor._selected(QRect(100, 200, 50, 50))
    editor._name.setText("Synthetic falling")
    editor._save()
    assert dialog.draft is not None
    return 1


def test_management_new_and_existing_profile_routes(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    db = DatabaseService(str(tmp_path / "management.db"))
    view = ManagementView(db)
    try:
        monkeypatch.setattr(VisualTargetProfileDialog, "exec", _teach)
        view._visual_targets_panel._import_btn.click()
        profile = db.load_visual_target_profile("Synthetic falling")
        assert profile.recognition_mode == "falling_v1"
        original = profile.positive_examples
        seen = []
        def inspect(dialog):
            seen.append(dialog._falling_editor is not None)
            dialog.reject()
            return 0
        monkeypatch.setattr(VisualTargetProfileDialog, "exec", inspect)
        view._visual_targets_panel._edit_fn(profile.name)
        legacy = VisualTargetProfile(profile_id=str(uuid4()), name="Existing legacy")
        db.save_visual_target_profile(legacy)
        view._visual_targets_panel._edit_fn(legacy.name)
        assert seen == [True, False]
        assert db.load_visual_target_profile(profile.name).positive_examples == original
        assert db.load_visual_target_profile(legacy.name).recognition_mode == "legacy"
    finally:
        view.deleteLater()
        db.close()
    assert app is not None


def test_flow_new_profile_preview_toggle_and_reopen(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    db = DatabaseService(str(tmp_path / "flow.db"))
    editor = FlowEditorView(db, DeviceSessionService())
    try:
        command = editor._make_command("click_visual_target")
        editor._flow.commands = [command]
        editor._rebuild_cards()
        # Mirror the main window's synchronous resource refresh.
        editor.resource_saved.connect(editor.on_resource_saved)
        monkeypatch.setattr(VisualTargetProfileDialog, "exec", _teach)
        card = editor._card_by_step_id[command.step_id]
        button = card.findChild(QPushButton, "visualTargetProfileEditorButton")
        assert button is not None
        button.click()
        app.processEvents()
        assert command.params["preview_only"] is True
        profile = db.load_visual_target_profile_by_id(command.params["target_profile"])
        assert profile.recognition_mode == "falling_v1"
        card = editor._card_by_step_id[command.step_id]
        field = card.findChild(QWidget, "commandField_preview_only")
        toggle = field.findChild(QComboBox, "literalBooleanEditor")
        assert toggle.currentData() is True
        editor._flow.name = "Synthetic flow"
        db.save_flow(editor._flow.name, editor._flow)
        monkeypatch.setattr(editor, "confirm_discard_changes", lambda: True)
        monkeypatch.setattr(editor, "_choose_flow_to_load", lambda _: "Synthetic flow")
        editor._load_flow()
        loaded = editor._flow.commands[0]
        card = editor._card_by_step_id[loaded.step_id]
        field = card.findChild(QWidget, "commandField_preview_only")
        toggle = field.findChild(QComboBox, "literalBooleanEditor")
        assert toggle.currentData() is True
        toggle.setCurrentIndex(0)
        assert loaded.params["preview_only"]["value"] is False
        monkeypatch.setattr("automadin.ui.flow_editor.editor_view.confirm_document_preflight", lambda *_args, **_kwargs: True)
        assert editor._save_flow()
        assert db.load_flow("Synthetic flow").commands[0].params["preview_only"]["value"] is False
        seen = []
        def cancel_existing(dialog):
            seen.append(dialog._falling_editor._existing.profile_id)
            dialog.reject()
            return 0
        monkeypatch.setattr(VisualTargetProfileDialog, "exec", cancel_existing)
        card.findChild(QPushButton, "visualTargetProfileEditorButton").click()
        assert seen == [profile.profile_id]
        assert loaded.params["preview_only"]["value"] is False
    finally:
        editor.deleteLater()
        db.close()
