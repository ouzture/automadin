from __future__ import annotations

import io
import os
import sys
import threading
import time
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageDraw
from PySide6.QtCore import QEvent, QEventLoop, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QGroupBox, QLabel

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.capture_burst import CaptureBurst, CaptureBurstFrame
from automadin.services.visual_target_examples import validate_example_safe_point
from automadin.services.visual_target_matcher import VisualTargetCandidate
from automadin.services.visual_target_tracking import (
    VisualTargetTrackingResult,
    VisualTargetTrackingState,
)
from automadin.services.screen_capture import (
    CaptureCoordinateSpace,
    CaptureSource,
    CaptureSourceKind,
)
from automadin.ui.capture_burst_controller import CaptureBurstOperationController
from automadin.ui.visual_target_profile_dialog import VisualTargetProfileDialog


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _png() -> bytes:
    image = Image.new("RGB", (80, 60), "#dcecf5")
    ImageDraw.Draw(image).ellipse((25, 15, 50, 40), fill="#42a5dd")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _burst() -> CaptureBurst:
    source = CaptureSource(
        kind=CaptureSourceKind.FILE,
        identifier="synthetic.png",
        label="Synthetic fixture",
        coordinate_space=CaptureCoordinateSpace.OFFLINE_IMAGE,
    )
    return CaptureBurst(
        source=source,
        started_at_monotonic=1.0,
        frames=(CaptureBurstFrame(_png(), 80, 60, 1.1),),
    )


def _burst_with_frames(count: int) -> CaptureBurst:
    burst = _burst()
    return CaptureBurst(
        source=burst.source,
        started_at_monotonic=burst.started_at_monotonic,
        frames=tuple(
            CaptureBurstFrame(_png(), 80, 60, 1.1 + index * 0.1)
            for index in range(count)
        ),
    )


def _example() -> VisualTargetExample:
    mask = Image.new("L", (80, 60), 0)
    ImageDraw.Draw(mask).ellipse((25, 15, 50, 40), fill=255)
    mask_output = io.BytesIO()
    mask.save(mask_output, format="PNG")
    return VisualTargetExample(
        example_id="11111111-1111-1111-1111-111111111111",
        png_bytes=_png(),
        mask_png_bytes=mask_output.getvalue(),
        source_width=80,
        source_height=60,
        target_box=(0.3, 0.25, 0.7, 0.75),
    )


def test_dialog_is_staged_accessible_and_returns_a_local_draft() -> None:
    app = _app()
    dialog = VisualTargetProfileDialog()
    try:
        assert dialog.findChild(type(dialog._capture), "captureExampleBurstButton") is not None
        assert dialog._pages.currentIndex() == 0
        dialog._go_next()
        assert dialog._pages.currentIndex() == 1
        advanced = dialog.findChild(QGroupBox, "visualTargetAdvancedDetails")
        assert advanced is not None and not advanced.isChecked()

        dialog._positive.append(_example())
        dialog._refresh_coverage()
        dialog._name.setText("Icy snowflake")
        dialog._go_next()
        dialog._fresh_test_ready = True
        dialog.accept()

        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.draft is not None
        assert dialog.draft.profile.name == "Icy snowflake"
        assert len(dialog.draft.profile.positive_examples) == 1
        assert "raw" not in dialog._coverage.text().lower()
        app.processEvents()
    finally:
        dialog.deleteLater()


def test_fresh_check_blocks_search_area_that_excludes_learned_target() -> None:
    _app()
    example = _example()
    dialog = VisualTargetProfileDialog(
        existing=VisualTargetProfile(
            profile_id="22222222-2222-2222-2222-222222222222",
            name="Synthetic/Excluded target",
            search_policy={
                "mode": "fixed_region",
                "region": (0.0, 0.0, 0.35, 1.0),
            },
            positive_examples=[example],
        )
    )
    try:
        dialog._capture_fresh_test()

        assert dialog._operation_id is None
        assert dialog._pages.currentIndex() == 1
        assert "excludes 1 learned appearance" in dialog._status.text()
    finally:
        dialog.deleteLater()


def test_finish_requires_two_safe_confirmed_fresh_frames() -> None:
    _app()
    example = _example()
    dialog = VisualTargetProfileDialog(
        existing=VisualTargetProfile(
            profile_id="22222222-2222-2222-2222-222222222222",
            name="Synthetic/Ready target",
            tracking_policy={"mode": "immediate"},
            positive_examples=[example],
        )
    )
    try:
        dialog._pages.setCurrentIndex(dialog._pages.count() - 1)
        dialog._burst = _burst_with_frames(1)
        candidate = VisualTargetCandidate(
            20, 10, 36, 36, 0.95, 0.0, example.example_id, 0.0
        )
        one_result = (
            (
                0,
                VisualTargetTrackingResult(
                    VisualTargetTrackingState.CONFIRMED,
                    candidate,
                    (),
                ),
            ),
        )

        dialog._present_test_results(one_result)
        assert not dialog._fresh_test_ready
        assert not dialog._save.isEnabled()

        two_results = one_result + (
            (
                1,
                VisualTargetTrackingResult(
                    VisualTargetTrackingState.CONFIRMED,
                    candidate,
                    (),
                ),
            ),
        )
        dialog._burst = _burst_with_frames(2)
        dialog._present_test_results(two_results)

        assert dialog._fresh_test_ready
        assert dialog._save.isEnabled()
        assert "Ready to use" in dialog._test_result.text()
    finally:
        dialog.deleteLater()


def test_modal_fresh_test_result_presentation_returns_without_recursion() -> None:
    app = _app()
    example = _example()
    dialog = VisualTargetProfileDialog(
        existing=VisualTargetProfile(
            profile_id="22222222-2222-2222-2222-222222222222",
            name="Synthetic/Modal test target",
            tracking_policy={"mode": "immediate"},
            positive_examples=[example],
        )
    )
    dialog._pages.setCurrentIndex(dialog._pages.count() - 1)
    dialog._testing_burst = True
    dialog._burst = _burst_with_frames(9)
    candidate = VisualTargetCandidate(
        20,
        10,
        36,
        36,
        0.95,
        0.0,
        example.example_id,
        0.0,
    )
    results = tuple(
        (
            index,
            VisualTargetTrackingResult(
                VisualTargetTrackingState.CONFIRMED,
                candidate,
                (),
            ),
        )
        for index in range(9)
    )

    presentation_completed: list[bool] = []

    def present_results() -> None:
        dialog._present_test_results(results)
        presentation_completed.append(
            dialog._test_filmstrip.count() == 9
            and dialog._test_preview.pixmap() is not None
        )

    QTimer.singleShot(0, present_results)
    QTimer.singleShot(250, dialog.reject)
    try:
        assert dialog.exec() == QDialog.DialogCode.Rejected
        assert presentation_completed == [True]
        app.processEvents()
    finally:
        dialog.deleteLater()


def test_dialog_discards_transient_burst_when_cancelled() -> None:
    _app()
    dialog = VisualTargetProfileDialog()
    try:
        dialog._burst = _burst()
        dialog._on_crop_selected(dialog._screenshot.get_crop_rect_original() or dialog.rect())
        dialog.reject()
        assert dialog._burst is None
        assert dialog._annotations == []
    finally:
        dialog.deleteLater()


def test_capture_failure_discards_previous_transient_burst() -> None:
    _app()
    dialog = VisualTargetProfileDialog()
    try:
        dialog._burst = _burst()
        dialog._operation_id = "synthetic-operation"

        dialog._on_burst_failed("synthetic-operation", "Synthetic capture failure")

        assert dialog._burst is None
        assert dialog._annotations == []
        assert dialog._operation_id is None
    finally:
        dialog.deleteLater()


def test_dialog_without_own_operation_does_not_cancel_shared_controller() -> None:
    _app()

    class _SharedController:
        is_busy = True

        def __init__(self) -> None:
            self.cancelled: list[str | None] = []

        def cancel(self, operation_id: str | None) -> bool:
            self.cancelled.append(operation_id)
            return True

    dialog = VisualTargetProfileDialog()
    controller = _SharedController()
    try:
        dialog._burst_controller = controller  # type: ignore[assignment]
        dialog._operation_id = None
        dialog._clear_transient_data()

        assert controller.cancelled == []
        dialog._update_actions()
        assert not dialog._capture.isEnabled()
    finally:
        dialog._burst_controller = None
        dialog.deleteLater()


def test_shared_controller_disconnects_when_dialog_is_deleted(monkeypatch) -> None:
    app = _app()
    controller = CaptureBurstOperationController(object())  # type: ignore[arg-type]
    dialog = VisualTargetProfileDialog(burst_controller=controller)
    unhandled: list[BaseException] = []

    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda exc_type, exc, traceback: unhandled.append(exc),
    )
    dialog.deleteLater()
    QApplication.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    app.processEvents()

    controller.busy_changed.emit(False)
    app.processEvents()

    assert unhandled == []


def test_editing_profile_preserves_saved_policies() -> None:
    _app()
    profile = VisualTargetProfile(
        profile_id="22222222-2222-2222-2222-222222222222",
        name="Targets/Moving snowflake",
        variation_policy={
            "appearance": "animated",
            "rotation": "any_angle",
            "size": "may_change",
            "movement": "moves_quickly",
        },
        search_policy={"mode": "fixed_region", "region": (0.1, 0.2, 0.8, 0.9)},
        tracking_policy={"mode": "immediate"},
        click_policy={"mode": "lead", "safe_point": (0.4, 0.6)},
        positive_examples=[_example()],
    )
    dialog = VisualTargetProfileDialog(existing=profile)
    try:
        edited = dialog._build_profile(require_name=True)
        assert edited.profile_id == profile.profile_id
        assert edited.variation_policy == profile.variation_policy
        assert edited.search_policy == profile.search_policy
        assert edited.tracking_policy == profile.tracking_policy
        assert edited.click_policy == profile.click_policy
    finally:
        dialog.deleteLater()


def test_review_shows_compact_learned_thumbnail_and_validates_safe_point() -> None:
    _app()
    example = _example()
    profile = VisualTargetProfile(
        profile_id="22222222-2222-2222-2222-222222222222",
        name="Targets/Snowflake",
        positive_examples=[example],
    )
    dialog = VisualTargetProfileDialog(existing=profile)
    try:
        assert dialog._examples.maximumHeight() == 98
        assert "used automatically" in dialog.findChild(
            QLabel, "visualTargetLearnedHelp"
        ).text()
        target_item = dialog._examples.item(0)
        assert target_item.text() == "Target\nSaved"
        assert target_item.data(Qt.ItemDataRole.UserRole) == example
        assert not target_item.icon().isNull()

        dialog._on_safe_point_clicked(0, 0, 40.0, 50.0)
        assert dialog._safe_point == (0.4, 0.5)
        dialog._on_safe_point_clicked(0, 0, 1.0, 1.0)
        assert dialog._safe_point == (0.4, 0.5)
        assert "not foreground" in dialog._status.text()

        original_mask = dialog._positive[0].mask_png_bytes
        dialog._review_tool.setCurrentIndex(1)
        dialog._on_safe_point_clicked(0, 0, 10.0, 10.0)
        assert dialog._positive[0].mask_png_bytes != original_mask
        assert "mask corrected" in dialog._status.text()

        dialog._examples.setCurrentItem(dialog._examples.item(0))
        dialog._remove_selected_example()
        assert dialog._positive == []
        assert "removed" in dialog._status.text()
    finally:
        dialog.deleteLater()


def test_review_automatically_reconciles_safe_point_across_appearances() -> None:
    _app()
    first = replace(_example(), pinned=True)
    shifted_mask = Image.new("L", (80, 60), 0)
    ImageDraw.Draw(shifted_mask).ellipse((35, 15, 60, 40), fill=255)
    output = io.BytesIO()
    shifted_mask.save(output, format="PNG")
    second = replace(
        first,
        example_id="33333333-3333-3333-3333-333333333333",
        mask_png_bytes=output.getvalue(),
    )
    dialog = VisualTargetProfileDialog()
    try:
        dialog._positive = [first, second]
        dialog._safe_point = (0.35, 0.5)
        dialog._refresh_coverage()

        assert "adjusted" in dialog._safe_point_status.text().lower()
        for example in dialog._positive:
            validate_example_safe_point(example, dialog._safe_point)
    finally:
        dialog.deleteLater()


def test_fresh_test_safe_point_failure_stays_inside_dialog() -> None:
    _app()
    first = replace(_example(), pinned=True)
    left_mask = Image.new("L", (80, 60), 0)
    ImageDraw.Draw(left_mask).rectangle((2, 10, 20, 50), fill=255)
    left_output = io.BytesIO()
    left_mask.save(left_output, format="PNG")
    right_mask = Image.new("L", (80, 60), 0)
    ImageDraw.Draw(right_mask).rectangle((60, 10, 78, 50), fill=255)
    right_output = io.BytesIO()
    right_mask.save(right_output, format="PNG")
    first = replace(first, mask_png_bytes=left_output.getvalue())
    second = replace(
        first,
        example_id="33333333-3333-3333-3333-333333333333",
        mask_png_bytes=right_output.getvalue(),
    )
    dialog = VisualTargetProfileDialog()
    try:
        dialog._positive = [first, second]
        dialog._refresh_coverage()

        dialog._run_fresh_test(_burst())

        assert "No safe click point overlaps" in dialog._status.text()
        assert dialog._crop_tools.isChecked()
        assert not dialog._tasks
    finally:
        dialog.deleteLater()


def test_captured_frames_are_visible_together_and_one_mark_starts_teaching() -> None:
    _app()
    dialog = VisualTargetProfileDialog()
    try:
        dialog._burst = _burst_with_frames(9)
        dialog._teaching_review = dialog._teaching_review.captured("synthetic-burst", 9)
        dialog._selected_frame_index = dialog._teaching_review.selected_frame_index
        dialog._render_teaching_review()

        assert dialog._filmstrip.count() == 9
        assert dialog._filmstrip.gridSize().width() * 5 <= dialog.width()

        dialog._on_crop_selected(QRect(25, 15, 25, 25))

        assert dialog._annotations
        assert dialog._positive == []
        assert not dialog._use_target.isHidden()
        assert dialog._use_target.text() == "Use this target"
        assert "Selection ready" in dialog._status.text()
    finally:
        dialog.deleteLater()


def test_automatic_analysis_populates_visible_frame_states_and_examples() -> None:
    _app()
    dialog = VisualTargetProfileDialog()
    try:
        dialog._burst = _burst_with_frames(4)
        dialog._teaching_review = dialog._teaching_review.captured("synthetic-burst", 4)
        dialog._selected_frame_index = 2
        dialog._teaching_review = dialog._teaching_review.select_frame(2)
        dialog._on_crop_selected(QRect(25, 15, 25, 25))
        seed = dialog._annotations[0]
        dialog._teaching_review = dialog._teaching_review.analyzing()

        result = dialog._analyze_teaching_burst(
            dialog._teaching_review.burst_id,
            dialog._burst,
            seed,
        )
        dialog._on_task_completed("analyze", result, "")

        assert dialog._filmstrip.count() == 4
        assert dialog._teaching_review.found_count == 4
        assert dialog._teaching_review.used_count >= 1
        assert dialog._positive
        assert "Found the target in 4 of 4 frames" in dialog._burst_summary.text()
    finally:
        dialog.deleteLater()


def test_fresh_test_pose_is_added_only_after_explicit_promotion() -> None:
    app = _app()
    example = _example()
    profile = VisualTargetProfile(
        profile_id="22222222-2222-2222-2222-222222222222",
        name="Targets/Snowflake",
        tracking_policy={"mode": "immediate"},
        positive_examples=[example],
    )
    dialog = VisualTargetProfileDialog(existing=profile)
    try:
        dialog._burst = _burst()
        candidate = VisualTargetCandidate(
            20,
            10,
            36,
            36,
            0.95,
            0.0,
            example.example_id,
            0.0,
        )
        results = (
            (
                0,
                VisualTargetTrackingResult(
                    VisualTargetTrackingState.CONFIRMED,
                    candidate,
                    (),
                ),
            ),
        )

        dialog._present_test_results(results)
        assert len(dialog._positive) == 1
        assert dialog._promote_test.isEnabled()
        assert dialog._test_filmstrip.count() == 1
        assert not dialog._test_filmstrip.isHidden()
        assert not dialog._test_preview.isHidden()
        assert dialog._test_filmstrip.iconSize() == QSize(132, 176)
        assert "confirmed" in dialog._test_filmstrip.item(0).text().lower()
        assert "every learned appearance" in dialog._test_result.text().lower()
        assert "Frame 1 of 1" in dialog._test_filmstrip.item(0).toolTip()

        dialog._promote_test_pose()
        deadline = time.monotonic() + 2
        while len(dialog._positive) == 1 and time.monotonic() < deadline:
            app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 25)
        assert len(dialog._positive) == 2
        assert dialog._positive[-1].provenance == "promoted_test"
        assert any(
            "Fresh test" in dialog._examples.item(index).text()
            for index in range(dialog._examples.count())
        )
    finally:
        dialog.deleteLater()


def test_only_selected_confirmed_test_frame_can_be_promoted() -> None:
    _app()
    example = _example()
    profile = VisualTargetProfile(
        profile_id="22222222-2222-2222-2222-222222222222",
        name="Targets/Snowflake",
        tracking_policy={"mode": "immediate"},
        positive_examples=[example],
    )
    dialog = VisualTargetProfileDialog(existing=profile)
    try:
        dialog._burst = _burst_with_frames(2)
        candidate = VisualTargetCandidate(
            20,
            10,
            36,
            36,
            0.95,
            0.0,
            example.example_id,
            0.0,
        )
        dialog._present_test_results(
            (
                (
                    0,
                    VisualTargetTrackingResult(
                        VisualTargetTrackingState.CONFIRMED,
                        candidate,
                        (),
                    ),
                ),
                (
                    1,
                    VisualTargetTrackingResult(
                        VisualTargetTrackingState.ABSENT,
                        None,
                        (),
                    ),
                ),
            )
        )

        dialog._on_test_frame_selected(1)
        assert not dialog._promote_test.isEnabled()
        assert "target not found" in dialog._test_frame_detail.text().lower()

        dialog._on_test_frame_selected(0)
        assert dialog._promote_test.isEnabled()
        assert "target confirmed" in dialog._test_frame_detail.text().lower()
    finally:
        dialog.deleteLater()


def test_failed_fresh_test_offers_clear_recovery_paths() -> None:
    _app()
    example = _example()
    dialog = VisualTargetProfileDialog(
        existing=VisualTargetProfile(
            profile_id="22222222-2222-2222-2222-222222222222",
            name="Targets/Snowflake",
            positive_examples=[example],
        )
    )
    try:
        dialog._burst = _burst()
        dialog._present_test_results(
            (
                (
                    0,
                    VisualTargetTrackingResult(
                        VisualTargetTrackingState.ABSENT,
                        None,
                        (),
                    ),
                ),
            )
        )

        assert not dialog._capture_more.isHidden()
        assert not dialog._review_settings.isHidden()
        assert "Does not rotate" in dialog._test_result.text()
        dialog._return_to_matching_settings()
        assert dialog._pages.currentIndex() == 1
    finally:
        dialog.deleteLater()


def test_timed_out_fresh_test_says_it_finished_and_offers_recovery() -> None:
    _app()
    dialog = VisualTargetProfileDialog(
        existing=VisualTargetProfile(
            profile_id="22222222-2222-2222-2222-222222222222",
            name="Targets/Snowflake",
            positive_examples=[_example()],
        )
    )
    try:
        dialog._burst = _burst()
        dialog._present_test_results(
            (
                (
                    0,
                    VisualTargetTrackingResult(
                        VisualTargetTrackingState.INCONCLUSIVE_BUDGET,
                        None,
                        (),
                    ),
                ),
            )
        )

        assert "Test finished" in dialog._test_result.text()
        assert "did not click" in dialog._test_result.text()
        assert not dialog._capture_more.isHidden()
        assert not dialog._review_settings.isHidden()
    finally:
        dialog.deleteLater()


class _OneBurstService:
    def capture_session(self, _session: object, *, is_cancelled):
        assert not is_cancelled()
        return _burst()


def test_burst_controller_delivers_result_and_releases_worker() -> None:
    app = _app()
    controller = CaptureBurstOperationController(_OneBurstService())  # type: ignore[arg-type]
    delivered: list[CaptureBurst] = []
    controller.capture_succeeded.connect(lambda _operation, burst: delivered.append(burst))
    controller.capture_session(object())  # type: ignore[arg-type]
    deadline = time.monotonic() + 2
    while not delivered and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 25)
    assert delivered and len(delivered[0].frames) == 1
    assert not controller.is_busy


class _CancellableBurstService:
    def __init__(self) -> None:
        self.started = threading.Event()

    def capture_session(self, _session: object, *, is_cancelled):
        self.started.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if is_cancelled():
                from automadin.services.capture_burst import CaptureBurstCancelledError

                raise CaptureBurstCancelledError("cancelled")
            time.sleep(0.005)
        return _burst()


def test_burst_controller_cancellation_never_delivers_partial_frames() -> None:
    app = _app()
    service = _CancellableBurstService()
    controller = CaptureBurstOperationController(service)  # type: ignore[arg-type]
    delivered: list[CaptureBurst] = []
    cancelled: list[str] = []
    controller.capture_succeeded.connect(lambda _operation, burst: delivered.append(burst))
    controller.capture_cancelled.connect(cancelled.append)
    operation = controller.capture_session(object())  # type: ignore[arg-type]
    assert service.started.wait(1)
    assert controller.cancel(operation)
    deadline = time.monotonic() + 2
    while not cancelled and time.monotonic() < deadline:
        app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 25)
    assert cancelled == [operation]
    assert delivered == []
    assert not controller.is_busy
