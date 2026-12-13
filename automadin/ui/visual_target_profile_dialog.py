"""Guided, non-persistent teaching UI for visual target profiles.

The dialog returns a validated draft.  Profile management and command wiring are
deliberately left to the next delivery phase.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QObject, QRect, QRunnable, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.capture_burst import CaptureBurst
from automadin.services.visual_target_compiler import examples_outside_search_region
from automadin.services.visual_target_examples import (
    BurstAnnotation,
    PixelBox,
    PreparedVisualTargetExample,
    VisualTargetExampleError,
    correct_example_mask,
    prepare_approved_example,
    propose_tracked_annotations,
    select_representative_poses,
    suggest_shared_safe_point,
    validate_example_safe_point,
)
from automadin.services.visual_target_tracking import (
    VisualTargetTemporalTracker,
    VisualTargetTrackingResult,
    VisualTargetTrackingState,
    resolve_candidate_safe_point,
)
from automadin.ui.capture_burst_controller import (
    CaptureBurstBusyError,
    CaptureBurstOperationController,
    CaptureBurstStartError,
)
from automadin.ui.theme import COLORS
from automadin.ui.visual_target_teaching_model import (
    TeachingBurstReview,
    TeachingBurstStage,
    TeachingFrameItem,
    TeachingFrameStatus,
)
from automadin.ui.widgets.interactive_screenshot import InteractiveScreenshotWidget
from automadin.ui.widgets.visual_target_filmstrip import VisualTargetBurstFilmstrip


@dataclass(frozen=True, slots=True)
class VisualTargetProfileDraft:
    """Validated in-memory result for Phase 7's future management surface."""

    profile: VisualTargetProfile


@dataclass(frozen=True, slots=True)
class _BurstAnalysisResult:
    burst_id: str
    annotations: tuple[BurstAnnotation, ...]
    prepared_by_frame: tuple[tuple[int, PreparedVisualTargetExample], ...]
    retained_frame_indices: frozenset[int]
    review_frame_indices: frozenset[int]


class _TaskSignals(QObject):
    completed = Signal(str, object, str)  # kind, result, user-safe error


class _TeachingTask(QRunnable):
    def __init__(self, kind: str, callback: Any) -> None:
        super().__init__()
        self._kind = kind
        self._callback = callback
        self.signals = _TaskSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self._callback()
        except (VisualTargetExampleError, ValueError, RuntimeError) as exc:
            self.signals.completed.emit(self._kind, None, str(exc))
        except Exception:
            self.signals.completed.emit(self._kind, None, "That step could not be completed. Try another burst.")
        else:
            self.signals.completed.emit(self._kind, result, "")


class VisualTargetProfileDialog(QDialog):
    """Staged teaching dialog retaining only transient burst data while open."""

    def __init__(
        self,
        *,
        device_selector: Any | None = None,
        burst_controller: CaptureBurstOperationController | None = None,
        existing: VisualTargetProfile | None = None,
        new_falling: bool = False,
        save_callback: Any | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Teach Visual Target")
        self.setModal(True)
        self.setObjectName("visualTargetProfileDialog")
        self.resize(980, 720)
        self._device_selector = device_selector
        self._existing_for_falling = existing
        self._draft: VisualTargetProfileDraft | None = None
        self._save_callback = save_callback
        self._persisted = False
        self._falling_editor = None
        if (existing is None and new_falling) or (
            existing is not None and existing.recognition_mode == "falling_v1"
        ):
            from automadin.ui.falling_target_editor import FallingTargetEditor

            self._falling_editor = FallingTargetEditor(
                device_selector, existing, self,
                save_callback=self._persist_falling if save_callback is not None else None,
            )
            QVBoxLayout(self).addWidget(self._falling_editor)
            self._falling_editor.saved.connect(self._accept_falling)
            self._falling_editor.cancelled.connect(self.reject)
            return
        self._burst_controller = burst_controller
        self._burst: CaptureBurst | None = None
        self._teaching_review = TeachingBurstReview.empty()
        self._test_review = TeachingBurstReview.empty()
        self._selected_frame_index = 0
        self._prepared_by_frame: dict[int, PreparedVisualTargetExample] = {}
        self._active_burst_example_ids: set[str] = set()
        self._burst_group_count = 0
        self._operation_id: str | None = None
        self._pending_new_burst = False
        self._annotations: list[BurstAnnotation] = []
        self._search_region: tuple[float, float, float, float] | None = None
        self._selection_mode = "target"
        self._testing_burst = False
        self._positive: list[VisualTargetExample] = []
        self._negative: list[VisualTargetExample] = []
        self._example_groups: dict[str, str] = {}
        self._current_group_label = "Example burst 1"
        self._last_discarded_pose_count = 0
        self._safe_point = (0.5, 0.5)
        self._safe_point_example: VisualTargetExample | None = None
        self._last_test_results: tuple[tuple[int, VisualTargetTrackingResult], ...] = ()
        self._fresh_test_ready = False
        self._draft: VisualTargetProfileDraft | None = None
        self._tasks: set[_TeachingTask] = set()
        self._build_ui()
        if existing is not None:
            self._existing_profile_id = existing.profile_id
            self._positive = list(existing.positive_examples)
            self._negative = list(existing.negative_examples)
            self._example_groups = {
                example.example_id: "Saved examples"
                for example in (*self._positive, *self._negative)
            }
            self._safe_point = tuple(existing.click_policy["safe_point"])
            self._name.setText(existing.name)
            self._appearance.setCurrentIndex(("same", "changes_slightly", "animated").index(existing.variation_policy["appearance"]))
            self._rotation.setCurrentIndex(("none", "some", "any_angle").index(existing.variation_policy["rotation"]))
            self._size.setCurrentIndex(("same", "may_change").index(existing.variation_policy["size"]))
            self._movement.setCurrentIndex(("stationary", "moves", "moves_quickly").index(existing.variation_policy["movement"]))
            if existing.search_policy["mode"] == "fixed_region":
                region = existing.search_policy["region"]
                assert isinstance(region, tuple)
                self._search_region = region
                self._search.setCurrentIndex(1)
                self._set_search_area.setText("Change search area")
            self._require_confirm.setChecked(existing.tracking_policy["mode"] == "confirm")
            self._click.setCurrentIndex(1 if existing.click_policy["mode"] == "lead" else 0)
        self._connect_readiness_invalidation()
        self._connect_controller()
        self._refresh_coverage()
        self._update_actions()

    @property
    def draft(self) -> VisualTargetProfileDraft | None:
        return self._draft

    @property
    def persisted(self) -> bool:
        return self._persisted

    def _persist_falling(self, profile: VisualTargetProfile) -> bool:
        if not self._save_callback(profile):
            return False
        self._persisted = True
        self._draft = VisualTargetProfileDraft(profile)
        return True

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        title = QLabel("Teach a visual target")
        title.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 15pt; font-weight: 650;")
        root.addWidget(title)
        self._status = QLabel("Capture a short example burst, then mark the target once.")
        self._status.setWordWrap(True)
        self._status.setObjectName("visualTargetStatus")
        root.addWidget(self._status)
        self._pages = QStackedWidget()
        self._pages.addWidget(self._teaching_page())
        self._pages.addWidget(self._behaviour_page())
        self._pages.addWidget(self._review_page())
        root.addWidget(self._pages, 1)
        buttons = QHBoxLayout()
        self._back = QPushButton("Back")
        self._next = QPushButton("Continue")
        self._save = QPushButton("Finish and use target")
        cancel = QPushButton("Cancel")
        self._back.clicked.connect(self._go_back)
        self._next.clicked.connect(self._go_next)
        self._save.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(self._back)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self._next)
        buttons.addWidget(self._save)
        root.addLayout(buttons)

    def _teaching_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        text = QLabel(
            "1. Capture a short burst, then mark the target once. Automadin will "
            "show what it recognized across the captured frames."
        )
        text.setWordWrap(True)
        layout.addWidget(text)
        capture_row = QHBoxLayout()
        falling = QPushButton("Teach a falling target")
        falling.setObjectName("teachFallingTargetButton")
        falling.clicked.connect(self._open_falling_editor)
        falling.setVisible(self._existing_for_falling is None)
        capture_row.addWidget(falling)
        self._capture = QPushButton("Capture 3-second example")
        self._capture.setObjectName("captureExampleBurstButton")
        self._capture.clicked.connect(self._handle_capture_action)
        self._continue_without_review = QPushButton("Continue without uncertain frames")
        self._continue_without_review.clicked.connect(self._continue_without_uncertain)
        self._continue_without_review.setVisible(False)
        capture_row.addWidget(self._capture)
        capture_row.addWidget(self._continue_without_review)
        self._burst_summary = QLabel("No burst captured yet.")
        self._burst_summary.setObjectName("visualTargetBurstSummary")
        self._burst_summary.setWordWrap(True)
        capture_row.addWidget(self._burst_summary, 1)
        capture_row.addStretch(1)
        layout.addLayout(capture_row)
        self._screenshot = InteractiveScreenshotWidget()
        self._screenshot.set_crop_requires_shift(False)
        self._screenshot.crop_selected.connect(self._on_crop_selected)
        layout.addWidget(self._screenshot, 1)
        self._filmstrip = VisualTargetBurstFilmstrip()
        self._filmstrip.frame_selected.connect(self._on_filmstrip_frame_selected)
        layout.addWidget(self._filmstrip)
        self._frame_state = QLabel("Capture a burst to begin.")
        self._frame_state.setObjectName("visualTargetFrameState")
        self._frame_state.setWordWrap(True)
        layout.addWidget(self._frame_state)
        evidence_row = QHBoxLayout()
        self._use_target = QPushButton("Use this target")
        self._use_target.setObjectName("useVisualTargetSeedButton")
        self._use_target.clicked.connect(self._use_target_seed)
        self._use_appearance = QPushButton("Yes, this is the target")
        self._use_appearance.clicked.connect(self._use_selected_appearance)
        self._remove_appearance = QPushButton("Remove from used appearances")
        self._remove_appearance.clicked.connect(self._remove_selected_appearance)
        self._correct_outline = QPushButton("Redraw the target")
        self._correct_outline.clicked.connect(self._begin_outline_correction)
        self._not_target = QPushButton("No, this is not the target")
        self._not_target.clicked.connect(self._reject_selected_candidate)
        self._next_review = QPushButton("Next item to review")
        self._next_review.clicked.connect(self._select_next_review)
        for button in (
            self._use_target,
            self._use_appearance,
            self._remove_appearance,
            self._correct_outline,
            self._not_target,
        ):
            evidence_row.addWidget(button)
        evidence_row.addStretch(1)
        evidence_row.addWidget(self._next_review)
        layout.addLayout(evidence_row)
        self._approved_summary = QLabel("Approved so far: no appearances")
        self._approved_summary.setObjectName("visualTargetApprovedSummary")
        layout.addWidget(self._approved_summary)
        return page

    def _behaviour_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        intro = QLabel("2. Describe what a person would notice. Automadin tunes matching from these choices.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self._name = QLineEdit()
        self._name.setPlaceholderText("e.g. Icy snowflake")
        self._appearance = QComboBox()
        self._appearance.addItems(["Looks the same", "Changes slightly", "Is animated"])
        self._rotation = QComboBox()
        self._rotation.addItems(["Does not rotate", "Rotates some", "Can be any angle"])
        self._size = QComboBox()
        self._size.addItems(["Stays the same size", "May change size"])
        self._movement = QComboBox()
        self._movement.addItems(["Stays still", "Moves", "Moves quickly"])
        self._search = QComboBox()
        self._search.addItems(["Search the whole screen", "Use the selected area"])
        self._set_search_area = QPushButton("Select search area")
        self._set_search_area.clicked.connect(self._begin_search_area_selection)
        self._click = QComboBox()
        self._click.addItems(["Click where it is now", "Lead a predictable moving target"])
        form.addRow("Name", self._name)
        form.addRow("Appearance", self._appearance)
        form.addRow("Rotation", self._rotation)
        form.addRow("Size", self._size)
        form.addRow("Movement", self._movement)
        form.addRow("Where to search", self._search)
        form.addRow("", self._set_search_area)
        form.addRow("When to click", self._click)
        layout.addLayout(form)
        advanced = QGroupBox("Advanced matching details")
        advanced.setCheckable(True)
        advanced.setChecked(False)
        advanced.setObjectName("visualTargetAdvancedDetails")
        advanced_layout = QVBoxLayout(advanced)
        advanced_content = QWidget()
        advanced_content_layout = QVBoxLayout(advanced_content)
        advanced_content_layout.setContentsMargins(0, 0, 0, 0)
        advanced_content_layout.addWidget(QLabel("Automatic tuning is normally recommended. Changing these options will use a custom match strategy."))
        self._require_confirm = QCheckBox("Wait for a second confirming frame before acting")
        self._require_confirm.setChecked(True)
        advanced_content_layout.addWidget(self._require_confirm)
        advanced_layout.addWidget(advanced_content)
        advanced_content.setVisible(False)
        advanced.toggled.connect(advanced_content.setVisible)
        layout.addWidget(advanced)
        layout.addStretch(1)
        return page

    def _review_page(self) -> QWidget:
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setObjectName("visualTargetReviewScrollArea")
        scroll.setWidgetResizable(True)
        content = QWidget()
        layout = QVBoxLayout(content)
        scroll.setWidget(content)
        page_layout.addWidget(scroll)
        learned_title = QLabel("What Automadin learned")
        learned_title.setStyleSheet("font-weight: 650;")
        layout.addWidget(learned_title)
        learned_help = QLabel(
            "Every target appearance below is used automatically when Automadin "
            "tests or finds this target. Selecting a thumbnail only lets you inspect "
            "or edit that saved appearance."
        )
        learned_help.setWordWrap(True)
        learned_help.setObjectName("visualTargetLearnedHelp")
        layout.addWidget(learned_help)
        self._coverage = QLabel()
        self._coverage.setWordWrap(True)
        self._coverage.setObjectName("visualTargetCoverageSummary")
        layout.addWidget(self._coverage)
        self._examples = QListWidget()
        self._examples.setObjectName("visualTargetExamples")
        self._examples.setViewMode(QListView.ViewMode.IconMode)
        self._examples.setFlow(QListView.Flow.LeftToRight)
        self._examples.setWrapping(False)
        self._examples.setMovement(QListView.Movement.Static)
        self._examples.setResizeMode(QListView.ResizeMode.Adjust)
        self._examples.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._examples.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._examples.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._examples.setIconSize(QSize(56, 56))
        self._examples.setGridSize(QSize(126, 88))
        self._examples.setMinimumHeight(98)
        self._examples.setMaximumHeight(98)
        self._examples.itemClicked.connect(self._select_saved_example)
        layout.addWidget(self._examples)
        self._remove_example = QPushButton("Remove selected example")
        self._remove_example.clicked.connect(self._remove_selected_example)
        learned_actions = QHBoxLayout()
        learned_actions.addWidget(self._remove_example)
        learned_actions.addStretch(1)
        layout.addLayout(learned_actions)

        self._safe_point_status = QLabel()
        self._safe_point_status.setWordWrap(True)
        self._safe_point_status.setObjectName("visualTargetSafePointStatus")
        layout.addWidget(self._safe_point_status)
        self._crop_tools = QGroupBox("Optional: adjust the click point or target mask")
        self._crop_tools.setCheckable(True)
        self._crop_tools.setChecked(False)
        crop_tools_layout = QVBoxLayout(self._crop_tools)
        crop_tools_content = QWidget()
        crop_tools_content_layout = QVBoxLayout(crop_tools_content)
        crop_tools_content_layout.setContentsMargins(0, 0, 0, 0)
        safe_help = QLabel(
            "Select a learned appearance, then click its foreground to set where "
            "Automadin should act. The crosshair rotates and scales with the target."
        )
        safe_help.setWordWrap(True)
        crop_tools_content_layout.addWidget(safe_help)
        self._review_tool = QComboBox()
        self._review_tool.setObjectName("visualTargetReviewTool")
        self._review_tool.addItems(
            [
                "Set safe click point",
                "Paint missing foreground",
                "Erase background",
            ]
        )
        crop_tools_content_layout.addWidget(self._review_tool)
        self._safe_point_preview = InteractiveScreenshotWidget()
        self._safe_point_preview.setMinimumHeight(100)
        self._safe_point_preview.setMaximumHeight(150)
        self._safe_point_preview.image_clicked.connect(self._on_safe_point_clicked)
        crop_tools_content_layout.addWidget(self._safe_point_preview)
        crop_tools_layout.addWidget(crop_tools_content)
        crop_tools_content.setVisible(False)
        self._crop_tools.toggled.connect(crop_tools_content.setVisible)
        layout.addWidget(self._crop_tools)

        test_title = QLabel("Test on new frames")
        test_title.setStyleSheet("font-weight: 650;")
        layout.addWidget(test_title)
        test_help = QLabel(
            "A fresh burst is only a test. Automadin checks every learned appearance "
            "against every new frame automatically; clicking a frame below only "
            "changes the large preview."
        )
        test_help.setWordWrap(True)
        test_help.setObjectName("visualTargetFreshTestHelp")
        layout.addWidget(test_help)
        row = QHBoxLayout()
        self._test = QPushButton("Capture fresh test burst")
        self._test.setObjectName("testVisualTargetFreshBurstButton")
        self._test.clicked.connect(self._capture_fresh_test)
        row.addWidget(self._test)
        self._promote_test = QPushButton("Add selected confirmed frame as an example")
        self._promote_test.setObjectName("promoteVisualTargetTestPoseButton")
        self._promote_test.clicked.connect(self._promote_test_pose)
        self._promote_test.setEnabled(False)
        row.addWidget(self._promote_test)
        self._capture_more = QPushButton("Back to capture more examples")
        self._capture_more.setObjectName("captureMoreVisualTargetExamplesButton")
        self._capture_more.clicked.connect(self._return_to_example_capture)
        self._capture_more.setVisible(False)
        row.addWidget(self._capture_more)
        self._review_settings = QPushButton("Review rotation and size settings")
        self._review_settings.setObjectName("reviewVisualTargetMatchingSettingsButton")
        self._review_settings.clicked.connect(self._return_to_matching_settings)
        self._review_settings.setVisible(False)
        row.addWidget(self._review_settings)
        row.addStretch(1)
        layout.addLayout(row)
        self._test_result = QLabel(
            "No fresh test yet. Testing never changes learned examples unless you "
            "explicitly add a confirmed frame."
        )
        self._test_result.setWordWrap(True)
        self._test_result.setObjectName("visualTargetTestResult")
        layout.addWidget(self._test_result)
        self._test_frame_detail = QLabel()
        self._test_frame_detail.setWordWrap(True)
        self._test_frame_detail.setObjectName("visualTargetFreshTestFrameDetail")
        self._test_frame_detail.setVisible(False)
        layout.addWidget(self._test_frame_detail)
        self._test_filmstrip = VisualTargetBurstFilmstrip()
        self._test_filmstrip.setObjectName("visualTargetFreshTestFilmstrip")
        self._test_filmstrip.set_thumbnail_metrics(
            icon_size=QSize(132, 176),
            grid_size=QSize(152, 214),
            height=224,
        )
        self._test_filmstrip.frame_selected.connect(self._on_test_frame_selected)
        self._test_filmstrip.setVisible(False)
        layout.addWidget(self._test_filmstrip)
        self._test_preview = InteractiveScreenshotWidget(enable_crop=False)
        self._test_preview.setObjectName("visualTargetFreshTestPreview")
        self._test_preview.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        self._test_preview.setMinimumHeight(220)
        self._test_preview.setVisible(False)
        layout.addWidget(self._test_preview, 1)
        return page

    def _connect_controller(self) -> None:
        if self._burst_controller is None:
            return
        self._burst_controller.capture_succeeded.connect(self._on_burst_succeeded)
        self._burst_controller.capture_failed.connect(self._on_burst_failed)
        self._burst_controller.capture_cancelled.connect(self._on_burst_cancelled)
        self._burst_controller.busy_changed.connect(self._on_burst_busy_changed)

    def _connect_readiness_invalidation(self) -> None:
        for combo in (
            self._appearance,
            self._rotation,
            self._size,
            self._movement,
            self._search,
            self._click,
        ):
            combo.currentIndexChanged.connect(self._invalidate_readiness)
        self._require_confirm.toggled.connect(self._invalidate_readiness)

    def _invalidate_readiness(self, *_args: object) -> None:
        was_ready = self._fresh_test_ready
        self._fresh_test_ready = False
        if was_ready:
            self._test_result.setText(
                "The target changed. Capture a new check before finishing."
            )
            self._set_status(self._test_result.text())
        self._update_actions()

    @Slot(bool)
    def _on_burst_busy_changed(self, _busy: bool) -> None:
        self._update_actions()

    def _start_burst(self, *, testing: bool) -> None:
        if self._burst_controller is None or self._device_selector is None:
            self._set_status("Choose a capture source before teaching this target.", True)
            return
        session = self._device_selector.get_selected_session()
        if session is None:
            self._set_status("Choose a capture source before teaching this target.", True)
            return
        self._last_test_results = ()
        self._promote_test.setEnabled(False)
        self._testing_burst = testing
        self._fresh_test_ready = False
        self._discard_current_burst()
        try:
            self._operation_id = self._burst_controller.capture_session(session)
        except (CaptureBurstBusyError, CaptureBurstStartError) as exc:
            self._set_status(str(exc), True)
        else:
            self._teaching_review = replace(
                self._teaching_review,
                stage=TeachingBurstStage.CAPTURING,
            )
            self._set_status("Capturing examples… Keep the target visible.")
            self._burst_summary.setText("Capturing examples…")
        self._update_actions()

    def _capture_fresh_test(self) -> None:
        try:
            profile = self._build_profile(require_name=False)
        except ValueError as exc:
            self._set_status(str(exc), True)
            return
        excluded = examples_outside_search_region(profile)
        if excluded:
            count = len(excluded)
            self._pages.setCurrentIndex(1)
            self._set_status(
                "The selected search area excludes "
                f"{count} learned appearance{'s' if count != 1 else ''}. "
                "Search the whole screen or enlarge the selected area before checking.",
                True,
            )
            self._update_actions()
            return
        self._start_burst(testing=True)

    def _handle_capture_action(self) -> None:
        if self._operation_id is not None and self._burst_controller is not None:
            self._burst_controller.cancel(self._operation_id)
            self._set_status("Cancelling capture…")
            return
        if self._teaching_review.unresolved_review_count:
            self._pending_new_burst = True
            self._continue_without_review.setText(
                "Continue without "
                f"{self._teaching_review.unresolved_review_count} uncertain frame(s)"
            )
            self._continue_without_review.setVisible(True)
            self._set_status(
                f"{self._teaching_review.unresolved_review_count} frames need a quick "
                "check. Review them or continue without those uncertain frames."
            )
            self._select_next_review()
            self._update_actions()
            return
        self._start_burst(testing=False)

    def _continue_without_uncertain(self) -> None:
        self._pending_new_burst = False
        self._continue_without_review.setVisible(False)
        self._start_burst(testing=False)

    @Slot(str, object)
    def _on_burst_succeeded(self, operation_id: str, burst: CaptureBurst) -> None:
        if operation_id != self._operation_id:
            return
        self._operation_id = None
        if self._testing_burst:
            self._burst = burst
            self._selected_frame_index = 0
            self._show_selected_frame()
            self._run_fresh_test(burst)
        else:
            self._burst = burst
            self._burst_group_count += 1
            self._current_group_label = f"Example burst {self._burst_group_count}"
            self._teaching_review = TeachingBurstReview.captured(
                str(uuid4()),
                len(burst.frames),
            )
            self._selected_frame_index = self._teaching_review.selected_frame_index
            self._annotations.clear()
            self._prepared_by_frame.clear()
            self._active_burst_example_ids.clear()
            self._render_teaching_review()
            self._show_selected_frame()
            self._set_status("Drag a box around the target in one frame.")
        self._update_actions()

    @Slot(str, str)
    def _on_burst_failed(self, operation_id: str, message: str) -> None:
        if operation_id == self._operation_id:
            self._operation_id = None
            self._discard_current_burst()
            self._set_status(message, True)
            self._update_actions()

    @Slot(str)
    def _on_burst_cancelled(self, operation_id: str) -> None:
        if operation_id == self._operation_id:
            self._operation_id = None
            self._discard_current_burst()
            self._set_status("Example burst cancelled.")
            self._update_actions()

    def _show_selected_frame(self) -> None:
        if self._burst is None or not self._burst.frames:
            return
        if not 0 <= self._selected_frame_index < len(self._burst.frames):
            self._selected_frame_index = 0
        frame = self._burst.frames[self._selected_frame_index]
        pixmap = QPixmap()
        pixmap.loadFromData(frame.png_bytes, "PNG")
        self._screenshot.set_screenshot_pixmap(pixmap)
        annotation = next(
            (
                item
                for item in self._annotations
                if item.frame_index == self._selected_frame_index
            ),
            None,
        )
        if annotation is not None and not self._testing_burst:
            box = annotation.target_box
            self._screenshot.set_crop_selection_original(
                QRect(box.left, box.top, box.width, box.height)
            )
        result = next(
            (
                result
                for index, result in self._last_test_results
                if index == self._selected_frame_index
            ),
            None,
        )
        if result is not None and (
            result.candidate is not None or result.rejected_candidates
        ):
            self._draw_overlay(result)

    @Slot(QRect)
    def _on_crop_selected(self, rect: QRect) -> None:
        if self._selection_mode == "search_area":
            if self._burst is None or not self._burst.frames:
                return
            frame = self._burst.frames[self._selected_frame_index]
            self._search_region = (
                rect.left() / frame.width,
                rect.top() / frame.height,
                (rect.left() + rect.width()) / frame.width,
                (rect.top() + rect.height()) / frame.height,
            )
            self._selection_mode = "target"
            self._set_search_area.setText("Change search area")
            self._search.setCurrentIndex(1)
            self._set_status("Search area saved.")
            return
        annotation = BurstAnnotation(
            frame_index=self._selected_frame_index,
            target_box=PixelBox(rect.left(), rect.top(), rect.left() + rect.width(), rect.top() + rect.height()),
            provenance="manual",
        )
        self._annotations = [item for item in self._annotations if item.frame_index != annotation.frame_index]
        self._annotations.append(annotation)
        if self._teaching_review.stage in {
            TeachingBurstStage.NEEDS_MARK,
            TeachingBurstStage.READY_TO_ANALYZE,
        }:
            self._teaching_review = self._teaching_review.with_seed(annotation)
            self._set_status("Selection ready. Choose Use this target.")
        elif self._teaching_review.stage is TeachingBurstStage.REVIEW:
            self._teaching_review = self._teaching_review.replace_selected_annotation(
                annotation,
                use_appearance=True,
            )
            self._prepare_corrected_appearance(annotation)
            self._set_status("Corrected outline saved as a useful appearance.")
        self._selection_mode = "target"
        self._render_teaching_review()
        self._update_actions()

    def _begin_search_area_selection(self) -> None:
        if self._burst is None:
            self._set_status("Capture an example burst before setting a search area.", True)
            return
        self._selection_mode = "search_area"
        self._pages.setCurrentIndex(0)
        self._set_status("Drag around the part of the screen where this target may appear.")

    @Slot(int)
    def _on_filmstrip_frame_selected(self, frame_index: int) -> None:
        if self._burst is None or not 0 <= frame_index < len(self._burst.frames):
            return
        self._selected_frame_index = frame_index
        if self._teaching_review.items:
            self._teaching_review = self._teaching_review.select_frame(frame_index)
        self._show_selected_frame()
        self._refresh_selected_frame_state()
        self._update_actions()

    def _use_target_seed(self) -> None:
        seed = next(
            (
                item
                for item in self._annotations
                if item.frame_index == self._selected_frame_index
            ),
            None,
        )
        if self._burst is None or seed is None:
            self._set_status("Drag a box around the target in one frame.", True)
            return
        burst = self._burst
        burst_id = self._teaching_review.burst_id
        self._teaching_review = self._teaching_review.analyzing()
        self._render_teaching_review()
        self._run_task(
            "analyze",
            lambda: self._analyze_teaching_burst(burst_id, burst, seed),
        )
        self._set_status(f"Finding this target in {len(burst.frames)} frames…")
        self._update_actions()

    @staticmethod
    def _analyze_teaching_burst(
        burst_id: str,
        burst: CaptureBurst,
        seed: BurstAnnotation,
    ) -> _BurstAnalysisResult:
        annotations = propose_tracked_annotations(burst, seed)
        prepared_by_frame: list[tuple[int, PreparedVisualTargetExample]] = []
        review_frames: set[int] = set()
        eligible_examples: list[VisualTargetExample] = []
        example_frame_indices: dict[str, int] = {}
        for annotation in annotations:
            is_seed = annotation.frame_index == seed.frame_index
            accepted = annotation.accept(pinned=False)
            try:
                prepared = prepare_approved_example(burst, accepted)
            except VisualTargetExampleError:
                review_frames.add(annotation.frame_index)
                continue
            prepared_by_frame.append((annotation.frame_index, prepared))
            example_frame_indices[prepared.example.example_id] = annotation.frame_index
            if is_seed or annotation.confidence is None or annotation.confidence >= 0.55:
                eligible_examples.append(prepared.example)
            else:
                review_frames.add(annotation.frame_index)
        if seed.frame_index not in {index for index, _prepared in prepared_by_frame}:
            raise VisualTargetExampleError(
                "The marked target could not be prepared safely. Mark it again in a clearer frame."
            )
        selection = select_representative_poses(
            eligible_examples,
            max_unpinned=6,
            preserve_pinned=False,
        )
        retained_frames = {
            example_frame_indices[example.example_id]
            for example in selection.retained
        }
        return _BurstAnalysisResult(
            burst_id=burst_id,
            annotations=annotations,
            prepared_by_frame=tuple(prepared_by_frame),
            retained_frame_indices=frozenset(retained_frames),
            review_frame_indices=frozenset(review_frames),
        )

    def _render_teaching_review(self) -> None:
        if self._burst is None or not self._teaching_review.items:
            self._filmstrip.clear_frames()
            self._burst_summary.setText("No burst captured yet.")
            self._frame_state.setText("Capture a burst to begin.")
            return
        self._filmstrip.set_review(self._teaching_review, self._burst.frames)
        review = self._teaching_review
        if self._pending_new_burst and review.unresolved_review_count == 0:
            self._pending_new_burst = False
            self._continue_without_review.setVisible(False)
        if review.stage is TeachingBurstStage.NEEDS_MARK:
            summary = f"Burst {self._burst_group_count} · {review.frame_count} frames"
        elif review.stage is TeachingBurstStage.READY_TO_ANALYZE:
            summary = (
                f"Target marked in frame {review.selected_frame_index + 1} of "
                f"{review.frame_count}."
            )
        elif review.stage is TeachingBurstStage.ANALYZING:
            summary = f"Finding this target in {review.frame_count} frames…"
        elif review.stage is TeachingBurstStage.REVIEW:
            summary = (
                f"Found the target in {review.found_count} of {review.frame_count} "
                f"frames. Learned {review.used_count} distinct appearances."
            )
            if review.unresolved_review_count:
                summary += f" {review.unresolved_review_count} frames need a quick check."
        else:
            summary = f"Burst {self._burst_group_count} · {review.frame_count} frames"
        self._burst_summary.setText(summary)
        self._approved_summary.setText(
            f"Approved so far: {len(self._positive)} target appearance(s) and "
            f"{len(self._negative)} look-alike(s)"
        )
        self._refresh_selected_frame_state()

    def _refresh_selected_frame_state(self) -> None:
        item = self._teaching_review.selected_item
        if item is None:
            self._frame_state.setText("Capture a burst to begin.")
            return
        explanations = {
            TeachingFrameStatus.STARTING_EXAMPLE: "Learned; this marked target adds useful coverage.",
            TeachingFrameStatus.USED: "Learned; this appearance adds useful coverage.",
            TeachingFrameStatus.FOUND: "Found; this appearance is already covered, so nothing new was saved.",
            TeachingFrameStatus.REVIEW: "Automadin is unsure about this object. Confirm it or reject it.",
            TeachingFrameStatus.NOT_TARGET: "Marked as a look-alike that Automadin should ignore.",
            TeachingFrameStatus.NOT_FOUND: "The target was not safely recognized in this frame.",
        }
        self._frame_state.setText(
            f"Frame {item.frame_index + 1} of {self._teaching_review.frame_count} · "
            f"{explanations[item.status]}"
        )

    def _use_selected_appearance(self) -> None:
        item = self._teaching_review.selected_item
        prepared = self._prepared_by_frame.get(self._selected_frame_index)
        if item is None or prepared is None:
            self._set_status("Mark the target in this frame first.", True)
            return
        self._teaching_review = self._teaching_review.use_selected_appearance()
        approved = replace(prepared.example, pinned=False)
        prepared = replace(prepared, example=approved)
        self._prepared_by_frame[self._selected_frame_index] = prepared
        self._positive = [
            example for example in self._positive if example.example_id != approved.example_id
        ]
        self._negative = [
            example for example in self._negative if example.example_id != approved.example_id
        ]
        self._positive.append(approved)
        self._active_burst_example_ids.add(approved.example_id)
        self._example_groups[approved.example_id] = self._current_group_label
        self._refresh_coverage()
        self._render_teaching_review()
        self._set_status("Confirmed. Automadin will keep it only if it adds new coverage.")
        self._update_actions()

    def _remove_selected_appearance(self) -> None:
        try:
            self._teaching_review = self._teaching_review.remove_selected_appearance()
        except ValueError as exc:
            self._set_status(str(exc), True)
            return
        prepared = self._prepared_by_frame.get(self._selected_frame_index)
        if prepared is not None:
            example_id = prepared.example.example_id
            self._positive = [
                example for example in self._positive if example.example_id != example_id
            ]
            self._active_burst_example_ids.discard(example_id)
            self._example_groups.pop(example_id, None)
        self._refresh_coverage()
        self._render_teaching_review()
        self._set_status("This frame is no longer used as a saved appearance.")
        self._update_actions()

    def _reject_selected_candidate(self) -> None:
        prepared = self._prepared_by_frame.get(self._selected_frame_index)
        if prepared is None:
            self._set_status("There is no recognized target to reject in this frame.", True)
            return
        try:
            self._teaching_review = self._teaching_review.reject_selected_candidate()
        except ValueError as exc:
            self._set_status(str(exc), True)
            return
        example = prepared.example
        self._positive = [
            existing for existing in self._positive if existing.example_id != example.example_id
        ]
        if all(existing.example_id != example.example_id for existing in self._negative):
            self._negative.append(example)
        self._active_burst_example_ids.add(example.example_id)
        self._example_groups[example.example_id] = self._current_group_label
        self._refresh_coverage()
        self._render_teaching_review()
        self._set_status("This look-alike will be ignored.")
        self._update_actions()

    def _begin_outline_correction(self) -> None:
        if self._burst is None:
            return
        self._selection_mode = "correct"
        self._set_status("Drag a new box around the target in this frame.")

    def _prepare_corrected_appearance(self, annotation: BurstAnnotation) -> None:
        if self._burst is None:
            return
        burst = self._burst
        self._run_task(
            "corrected",
            lambda: (
                annotation.frame_index,
                prepare_approved_example(burst, annotation.accept(pinned=False)),
            ),
        )
        self._set_status("Preparing the corrected appearance…")

    def _select_next_review(self) -> None:
        frame_index = self._teaching_review.next_review_frame()
        if frame_index is None:
            self._set_status("There are no other frames needing review.")
            return
        self._filmstrip.select_frame(frame_index)

    def _prepare_selection(self, negative: bool) -> None:
        annotation = next(
            (
                item
                for item in self._annotations
                if item.frame_index == self._selected_frame_index
            ),
            None,
        )
        if self._burst is None or annotation is None:
            self._set_status("Drag around a target or look-alike first.", True)
            return
        burst = self._burst
        approved = annotation.accept(pinned=False)
        self._run_task("negative" if negative else "positive", lambda: prepare_approved_example(burst, approved))
        self._set_status("Preparing the approved crop…")

    def _run_fresh_test(self, burst: CaptureBurst) -> None:
        if not self._positive:
            self._set_status("Keep at least one target example before testing.", True)
            return
        try:
            profile = self._build_profile(require_name=False)
        except ValueError as exc:
            message = str(exc)
            self._test_result.setText(message)
            self._crop_tools.setChecked(True)
            self._set_status(message, True)
            self._update_actions()
            return
        tracker = VisualTargetTemporalTracker(profile)
        self._run_task(
            "test",
            lambda: tuple(
                (
                    index,
                    tracker.observe_frame(
                        frame.png_bytes,
                        frame.captured_at_monotonic,
                    ),
                )
                for index, frame in enumerate(burst.frames)
            ),
        )
        self._set_status("Testing a fresh burst without changing your examples…")

    def _run_task(self, kind: str, callback: Any) -> None:
        task = _TeachingTask(kind, callback)
        self._tasks.add(task)
        task.signals.completed.connect(self._on_task_completed)
        QThreadPool.globalInstance().start(task)

    @Slot(str, object, str)
    def _on_task_completed(self, kind: str, result: object, error: str) -> None:
        sender = self.sender()
        if isinstance(sender, _TaskSignals):
            self._tasks = {task for task in self._tasks if task.signals is not sender}
        if error:
            if kind == "analyze" and self._burst is not None:
                burst_id = self._teaching_review.burst_id or str(uuid4())
                self._teaching_review = TeachingBurstReview.captured(
                    burst_id,
                    len(self._burst.frames),
                )
                self._selected_frame_index = self._teaching_review.selected_frame_index
                self._annotations.clear()
                self._prepared_by_frame.clear()
                self._render_teaching_review()
                self._show_selected_frame()
            elif kind != "corrected":
                self._discard_current_burst()
            self._set_status(error, True)
            self._update_actions()
            return
        if kind == "analyze":
            analysis = result
            if not isinstance(analysis, _BurstAnalysisResult):
                self._update_actions()
                return
            if (
                self._burst is None
                or analysis.burst_id != self._teaching_review.burst_id
            ):
                self._update_actions()
                return
            self._positive = [
                example
                for example in self._positive
                if example.example_id not in self._active_burst_example_ids
            ]
            self._negative = [
                example
                for example in self._negative
                if example.example_id not in self._active_burst_example_ids
            ]
            for example_id in self._active_burst_example_ids:
                self._example_groups.pop(example_id, None)
            self._active_burst_example_ids.clear()
            self._annotations = list(analysis.annotations)
            self._prepared_by_frame = dict(analysis.prepared_by_frame)
            had_positive = bool(self._positive)
            for frame_index in sorted(analysis.retained_frame_indices):
                prepared = self._prepared_by_frame.get(frame_index)
                if prepared is None:
                    continue
                example = prepared.example
                self._positive.append(example)
                self._active_burst_example_ids.add(example.example_id)
                self._example_groups[example.example_id] = self._current_group_label
                if not had_positive:
                    self._safe_point = prepared.suggested_safe_point
                    had_positive = True
            self._teaching_review = self._teaching_review.with_analysis(
                analysis.annotations,
                retained_frame_indices=analysis.retained_frame_indices,
                review_frame_indices=analysis.review_frame_indices,
            )
            self._selected_frame_index = self._teaching_review.selected_frame_index
            self._refresh_coverage()
            self._render_teaching_review()
            self._show_selected_frame()
            self._set_status(self._burst_summary.text())
        elif kind == "corrected":
            frame_index, prepared = result  # type: ignore[misc]
            if not isinstance(frame_index, int) or not isinstance(
                prepared,
                PreparedVisualTargetExample,
            ):
                return
            previous = self._prepared_by_frame.get(frame_index)
            if previous is not None:
                previous_id = previous.example.example_id
                self._positive = [
                    example
                    for example in self._positive
                    if example.example_id != previous_id
                ]
                self._negative = [
                    example
                    for example in self._negative
                    if example.example_id != previous_id
                ]
                self._active_burst_example_ids.discard(previous_id)
                self._example_groups.pop(previous_id, None)
            self._prepared_by_frame[frame_index] = prepared
            self._positive.append(prepared.example)
            self._active_burst_example_ids.add(prepared.example.example_id)
            self._example_groups[prepared.example.example_id] = self._current_group_label
            self._refresh_coverage()
            self._render_teaching_review()
            self._show_selected_frame()
            self._set_status("Corrected outline saved as a useful appearance.")
        elif kind in {"positive", "negative", "promoted_test"}:
            prepared = result
            if kind in {"positive", "promoted_test"}:
                had_positive = bool(self._positive)
                self._positive.append(prepared.example)
                if not had_positive:
                    self._safe_point = prepared.suggested_safe_point
                self._example_groups[prepared.example.example_id] = (
                    "Fresh test" if kind == "promoted_test" else self._current_group_label
                )
            else:
                self._negative.append(prepared.example)
                self._example_groups[prepared.example.example_id] = self._current_group_label
            self._refresh_coverage()
            self._set_status(
                "Test appearance added explicitly."
                if kind == "promoted_test"
                else "Approved crop added. Add another burst whenever the target changes pose or appearance."
            )
        elif kind == "test":
            self._present_test_results(result)  # type: ignore[arg-type]
        self._update_actions()

    def _refresh_annotations(self) -> None:
        self._render_teaching_review()

    def _select_annotation(self, item: QListWidgetItem) -> None:
        annotation = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(annotation, BurstAnnotation):
            return
        self._filmstrip.select_frame(annotation.frame_index)

    def _remove_selected_annotation(self) -> None:
        self._reject_selected_candidate()

    def _refresh_coverage(self) -> None:
        self._fresh_test_ready = False
        selected_id = (
            self._safe_point_example.example_id
            if self._safe_point_example is not None
            else ""
        )
        positive_selection = select_representative_poses(
            self._positive,
            max_unpinned=6,
            preserve_pinned=False,
        )
        negative_selection = select_representative_poses(
            self._negative,
            max_unpinned=4,
            preserve_pinned=False,
        )
        self._positive = list(positive_selection.retained)
        self._negative = list(negative_selection.retained)
        safe_point_state = self._reconcile_safe_point()
        self._last_discarded_pose_count = (
            len(positive_selection.discarded_example_ids)
            + len(negative_selection.discarded_example_ids)
        )
        retained_ids = {
            example.example_id for example in (*self._positive, *self._negative)
        }
        if self._teaching_review.stage is TeachingBurstStage.REVIEW:
            retained_frames = {
                frame_index
                for frame_index, prepared in self._prepared_by_frame.items()
                if prepared.example.example_id
                in {example.example_id for example in self._positive}
            }
            self._teaching_review = self._teaching_review.with_retained_frames(
                retained_frames
            )
        self._example_groups = {
            example_id: group
            for example_id, group in self._example_groups.items()
            if example_id in retained_ids
        }
        self._examples.clear()
        grouped: dict[str, list[tuple[str, VisualTargetExample]]] = {}
        for example in self._positive:
            grouped.setdefault(
                self._example_groups.get(example.example_id, "Saved examples"),
                [],
            ).append(("Target", example))
        for example in self._negative:
            grouped.setdefault(
                self._example_groups.get(example.example_id, "Saved examples"),
                [],
            ).append(("Look-alike to ignore", example))
        selected_item: QListWidgetItem | None = None
        first_target_item: QListWidgetItem | None = None
        for group, examples in grouped.items():
            for label, example in examples:
                pixmap = QPixmap()
                pixmap.loadFromData(example.png_bytes, "PNG")
                icon = QIcon(
                    pixmap.scaled(
                        QSize(72, 72),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                short_group = group.removesuffix(" examples")
                item = QListWidgetItem(icon, f"{label}\n{short_group}")
                item.setData(Qt.ItemDataRole.UserRole, example)
                item.setData(
                    Qt.ItemDataRole.AccessibleTextRole,
                    f"{label} from {group}",
                )
                item.setToolTip(
                    f"{label} from {group}. All learned target appearances are used automatically."
                )
                self._examples.addItem(item)
                if label == "Target" and first_target_item is None:
                    first_target_item = item
                if example.example_id == selected_id:
                    selected_item = item
        if selected_item is not None or first_target_item is not None:
            item = selected_item or first_target_item
            assert item is not None
            self._examples.setCurrentItem(item)
            self._select_saved_example(item)
        if not self._positive:
            message = "No target examples yet. Capture a burst and keep a clear target crop."
        elif len(self._positive) == 1:
            message = "You have one target example. Add bursts if it rotates, moves, changes size, or looks different."
        else:
            message = f"You have {len(self._positive)} representative target poses"
            if self._burst_group_count:
                message += f" from {self._burst_group_count} burst(s)."
            else:
                message += " in this saved profile."
        if self._negative:
            message += f" {len(self._negative)} look-alike(s) will be ignored."
        if self._last_discarded_pose_count:
            message += (
                f" {self._last_discarded_pose_count} redundant unpinned pose(s) "
                "were not retained."
            )
        self._coverage.setText(message)
        self._refresh_safe_point_status(safe_point_state)

    def _reconcile_safe_point(self) -> str:
        if not self._positive:
            return "empty"
        try:
            for example in self._positive:
                validate_example_safe_point(example, self._safe_point)
        except VisualTargetExampleError:
            shared = suggest_shared_safe_point(self._positive)
            if shared is None:
                return "missing"
            self._safe_point = shared
            return "adjusted"
        return "valid"

    def _refresh_safe_point_status(self, state: str) -> None:
        if state == "missing":
            self._safe_point_status.setText(
                "No safe click point overlaps every learned appearance. Open the "
                "optional tools and correct any inaccurate foreground masks, or remove "
                "an incorrect appearance."
            )
            self._safe_point_status.setStyleSheet(f"color: {COLORS['error']};")
            return
        if state == "adjusted":
            self._safe_point_status.setText(
                "Automadin adjusted the safe click point so it stays on the foreground "
                "in every learned appearance."
            )
        elif state == "valid":
            self._safe_point_status.setText(
                "Safe click point is valid for every learned appearance."
            )
        else:
            self._safe_point_status.setText(
                "A safe click point will be chosen after the first appearance is learned."
            )
        self._safe_point_status.setStyleSheet(
            f"color: {COLORS['text_secondary']};"
        )

    def _select_saved_example(self, item: QListWidgetItem) -> None:
        example = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(example, VisualTargetExample) or example not in self._positive:
            return
        self._safe_point_example = example
        self._show_safe_point_preview()
        self._update_actions()

    def _remove_selected_example(self) -> None:
        item = self._examples.currentItem()
        example = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not isinstance(example, VisualTargetExample):
            self._set_status("Select a retained thumbnail to remove first.", True)
            return
        self._positive = [
            existing
            for existing in self._positive
            if existing.example_id != example.example_id
        ]
        self._negative = [
            existing
            for existing in self._negative
            if existing.example_id != example.example_id
        ]
        self._example_groups.pop(example.example_id, None)
        if (
            self._safe_point_example is not None
            and self._safe_point_example.example_id == example.example_id
        ):
            self._safe_point_example = None
        self._refresh_coverage()
        self._set_status("Retained example removed from this draft.")
        self._update_actions()

    def _show_safe_point_preview(self) -> None:
        example = self._safe_point_example
        if example is None:
            self._safe_point_preview.clear_screenshot()
            return
        pixmap = QPixmap()
        pixmap.loadFromData(example.png_bytes, "PNG")
        annotated = pixmap.copy()
        painter = QPainter(annotated)
        painter.setPen(QPen(QColor(COLORS["overlay_click"]), 2))
        x = round(self._safe_point[0] * max(0, annotated.width() - 1))
        y = round(self._safe_point[1] * max(0, annotated.height() - 1))
        painter.drawLine(x - 7, y, x + 7, y)
        painter.drawLine(x, y - 7, x, y + 7)
        painter.end()
        self._safe_point_preview.set_screenshot_pixmap(annotated)

    def _on_safe_point_clicked(
        self,
        _pixel_x: int,
        _pixel_y: int,
        percent_x: float,
        percent_y: float,
    ) -> None:
        example = self._safe_point_example
        if example is None:
            return
        point = (percent_x / 100.0, percent_y / 100.0)
        if self._review_tool.currentIndex() in {1, 2}:
            try:
                corrected = correct_example_mask(
                    example,
                    point,
                    foreground=self._review_tool.currentIndex() == 1,
                )
                validate_example_safe_point(corrected, self._safe_point)
            except VisualTargetExampleError as exc:
                self._set_status(str(exc), True)
                return
            self._positive = [
                corrected if item.example_id == example.example_id else item
                for item in self._positive
            ]
            self._safe_point_example = corrected
            self._refresh_coverage()
            self._set_status(
                "Foreground mask corrected. Continue painting or return to the safe click tool."
            )
            return
        try:
            for target_example in self._positive:
                validate_example_safe_point(target_example, point)
        except VisualTargetExampleError as exc:
            self._set_status(
                f"That point is not foreground in every saved appearance. {exc}",
                True,
            )
            return
        self._safe_point = point
        self._invalidate_readiness()
        self._show_safe_point_preview()
        self._refresh_safe_point_status("valid")
        self._set_status("Safe click point updated. The crosshair will follow rotation and scale.")

    def _build_test_review(
        self,
        results: tuple[tuple[int, VisualTargetTrackingResult], ...],
    ) -> TeachingBurstReview:
        items: list[TeachingFrameItem] = []
        for index, result in results:
            candidate = result.candidate
            annotation: BurstAnnotation | None = None
            if candidate is not None:
                annotation = BurstAnnotation(
                    frame_index=index,
                    target_box=PixelBox(
                        candidate.x,
                        candidate.y,
                        candidate.x + candidate.width,
                        candidate.y + candidate.height,
                    ),
                    provenance="fresh_test",
                    confidence=candidate.identity_score,
                )
            if result.state is VisualTargetTrackingState.CONFIRMED:
                status = TeachingFrameStatus.USED
            elif result.state in {
                VisualTargetTrackingState.PENDING_CONFIRMATION,
                VisualTargetTrackingState.AMBIGUOUS,
            }:
                status = TeachingFrameStatus.REVIEW
            elif result.rejected_candidates:
                status = TeachingFrameStatus.NOT_TARGET
                if annotation is None:
                    rejected = result.rejected_candidates[0]
                    annotation = BurstAnnotation(
                        frame_index=index,
                        target_box=PixelBox(
                            rejected.x,
                            rejected.y,
                            rejected.x + rejected.width,
                            rejected.y + rejected.height,
                        ),
                        provenance="fresh_test_rejected",
                        confidence=rejected.identity_score,
                    )
            elif result.state is VisualTargetTrackingState.INCONCLUSIVE_BUDGET:
                status = TeachingFrameStatus.TOO_SLOW
            else:
                status = TeachingFrameStatus.NOT_FOUND
            items.append(
                TeachingFrameItem(
                    frame_index=index,
                    annotation=annotation,
                    status=status,
                )
            )
        selected = next(
            (
                item.frame_index
                for item in items
                if item.status is TeachingFrameStatus.REVIEW
            ),
            next(
                (
                    item.frame_index
                    for item in items
                    if item.status is TeachingFrameStatus.USED
                ),
                0,
            ),
        )
        return TeachingBurstReview(
            burst_id="fresh-test",
            stage=TeachingBurstStage.REVIEW,
            frame_count=len(items),
            selected_frame_index=selected,
            items=tuple(items),
        )

    @Slot(int)
    def _on_test_frame_selected(self, frame_index: int) -> None:
        if self._burst is None or not 0 <= frame_index < len(self._burst.frames):
            return
        self._selected_frame_index = frame_index
        if self._test_review.items:
            self._test_review = self._test_review.select_frame(frame_index)
        result = next(
            (
                result
                for index, result in self._last_test_results
                if index == frame_index
            ),
            None,
        )
        if result is not None:
            self._draw_overlay(result)
        self._update_test_frame_detail()
        self._update_actions()

    def _selected_test_result(self) -> VisualTargetTrackingResult | None:
        return next(
            (
                result
                for index, result in self._last_test_results
                if index == self._selected_frame_index
            ),
            None,
        )

    def _update_test_frame_detail(self) -> None:
        result = self._selected_test_result()
        if result is None:
            self._test_frame_detail.clear()
            self._test_frame_detail.setVisible(False)
            return
        state_text = {
            VisualTargetTrackingState.CONFIRMED: "target confirmed",
            VisualTargetTrackingState.PENDING_CONFIRMATION: "possible target; confirmation needed",
            VisualTargetTrackingState.AMBIGUOUS: "uncertain between multiple candidates",
            VisualTargetTrackingState.ABSENT: "target not found",
            VisualTargetTrackingState.LOST: "target was lost",
            VisualTargetTrackingState.INCONCLUSIVE_BUDGET: "could not check in time",
        }[result.state]
        self._test_frame_detail.setText(
            f"Selected frame {self._selected_frame_index + 1}: {state_text}. "
            "Every learned appearance was checked automatically."
        )
        self._test_frame_detail.setVisible(True)

    def _present_test_results(
        self,
        results: tuple[tuple[int, VisualTargetTrackingResult], ...],
    ) -> None:
        self._last_test_results = results
        if self._burst is not None and results:
            self._test_review = self._build_test_review(results)
            self._selected_frame_index = self._test_review.selected_frame_index
            self._test_filmstrip.set_review(
                self._test_review,
                self._burst.frames,
                status_labels={
                    TeachingFrameStatus.USED: "Confirmed",
                    TeachingFrameStatus.REVIEW: "Needs confirmation",
                    TeachingFrameStatus.NOT_TARGET: "Rejected look-alike",
                    TeachingFrameStatus.NOT_FOUND: "Not found",
                    TeachingFrameStatus.TOO_SLOW: "Could not check in time",
                },
            )
            self._test_filmstrip.setVisible(True)
            self._test_preview.setVisible(True)
            self._safe_point_preview.setVisible(False)
            self._examples.setMaximumHeight(98)
        accepted = next(
            (
                (index, result)
                for index, result in results
                if result.state is VisualTargetTrackingState.CONFIRMED
            ),
            None,
        )
        ambiguous = any(
            result.state is VisualTargetTrackingState.AMBIGUOUS
            for _index, result in results
        )
        confirmed_count = sum(
            result.state is VisualTargetTrackingState.CONFIRMED
            for _index, result in results
        )
        pending_count = sum(
            result.state is VisualTargetTrackingState.PENDING_CONFIRMATION
            for _index, result in results
        )
        rejected_count = sum(
            len(result.rejected_candidates) for _index, result in results
        )
        budget_count = sum(
            result.state is VisualTargetTrackingState.INCONCLUSIVE_BUDGET
            for _index, result in results
        )
        click_points_safe = self._confirmed_test_click_points_are_safe(results)
        self._fresh_test_ready = (
            confirmed_count >= 2
            and budget_count == 0
            and click_points_safe
        )
        if accepted is not None and accepted[1].candidate is not None:
            prefix = "Ready to use. " if self._fresh_test_ready else ""
            suffix = (
                ""
                if self._fresh_test_ready
                else " At least two consistent confirmed frames are required before finishing."
            )
            self._test_result.setText(
                f"{prefix}Every learned appearance was checked automatically. Target confirmed "
                f"in {confirmed_count} of {len(results)} frame(s); "
                f"{pending_count} awaited confirmation and {rejected_count} look-alike "
                f"candidate(s) were rejected. No click was made.{suffix}"
            )
            if self._burst is not None:
                self._selected_frame_index = accepted[0]
                self._draw_overlay(accepted[1])
        elif budget_count:
            self._test_result.setText(
                "Test finished—this screen is not waiting for another step. "
                "Automadin could not decide within the safety time limit in "
                f"{budget_count} frame(s), so it did not click. Use the buttons above "
                "to review the matching settings or capture clearer examples."
            )
        elif ambiguous:
            self._test_result.setText(
                "Every learned appearance was tested automatically. More than one "
                "plausible target was found, so Automadin waited. "
                f"{rejected_count} look-alike candidate(s) were rejected. Add a "
                "look-alike to ignore or more distinct target poses."
            )
        elif pending_count:
            self._test_result.setText(
                "Every learned appearance was tested automatically. Automadin saw a "
                f"possible target in {pending_count} frame(s), "
                "but did not receive enough confirming evidence. No click was made."
            )
        else:
            self._test_result.setText(
                "Every learned appearance was tested automatically, but the target was "
                f"not confirmed in any frame. {rejected_count} look-alike candidate(s) "
                "were rejected. The current assumptions are "
                f"‘{self._rotation.currentText()}’ and ‘{self._size.currentText()}’. "
                "Review those settings, capture more examples showing this appearance, "
                "or inspect the learned crop and mask."
            )
        if accepted is None:
            display = next(
                (
                    (index, result)
                    for index, result in results
                    if result.candidate is not None or result.rejected_candidates
                ),
                None,
            )
            if display is not None and self._burst is not None:
                self._selected_frame_index = display[0]
                self._draw_overlay(display[1])
        self._capture_more.setVisible(accepted is None)
        self._review_settings.setVisible(accepted is None)
        self._update_test_frame_detail()
        self._update_actions()
        self._set_status(self._test_result.text())

    def _confirmed_test_click_points_are_safe(
        self,
        results: tuple[tuple[int, VisualTargetTrackingResult], ...],
    ) -> bool:
        if self._burst is None:
            return False
        try:
            profile = self._build_profile(require_name=False)
            for frame_index, result in results:
                if result.state is not VisualTargetTrackingState.CONFIRMED:
                    continue
                if result.candidate is None or not 0 <= frame_index < len(self._burst.frames):
                    return False
                point = resolve_candidate_safe_point(profile, result.candidate)
                frame = self._burst.frames[frame_index]
                if not 0 <= point[0] < frame.width or not 0 <= point[1] < frame.height:
                    return False
        except ValueError:
            return False
        return True

    def _draw_overlay(self, result: VisualTargetTrackingResult) -> None:
        if self._burst is None or not self._burst.frames:
            return
        pixmap = QPixmap()
        pixmap.loadFromData(
            self._burst.frames[self._selected_frame_index].png_bytes,
            "PNG",
        )
        annotated = pixmap.copy()
        painter = QPainter(annotated)
        for rejected in result.rejected_candidates:
            painter.setPen(QPen(QColor(COLORS["error"]), 2))
            painter.drawRect(rejected.x, rejected.y, rejected.width, rejected.height)
        candidate = result.candidate
        if candidate is not None:
            color = (
                COLORS["overlay_match"]
                if result.state is VisualTargetTrackingState.CONFIRMED
                else COLORS["warning"]
            )
            painter.setPen(QPen(QColor(color), 3))
            painter.drawRect(candidate.x, candidate.y, candidate.width, candidate.height)
            try:
                point = resolve_candidate_safe_point(
                    self._build_profile(require_name=False),
                    candidate,
                )
            except ValueError:
                point = None
            if point is not None:
                x, y = round(point[0]), round(point[1])
                painter.setPen(QPen(QColor(COLORS["overlay_click"]), 2))
                painter.drawLine(x - 8, y, x + 8, y)
                painter.drawLine(x, y - 8, x, y + 8)
        if result.runner_up is not None:
            runner = result.runner_up
            painter.setPen(QPen(QColor(COLORS["warning"]), 2))
            painter.drawRect(runner.x, runner.y, runner.width, runner.height)
        if len(result.observations) > 1:
            painter.setPen(QPen(QColor(COLORS["overlay_best"]), 2))
            centers = [observation.center for observation in result.observations]
            for start, end in zip(centers, centers[1:]):
                painter.drawLine(
                    round(start[0]),
                    round(start[1]),
                    round(end[0]),
                    round(end[1]),
                )
        painter.end()
        target = self._test_preview if self._testing_burst else self._screenshot
        target.set_screenshot_pixmap(annotated)

    def _promote_test_pose(self) -> None:
        if self._burst is None:
            return
        selected = next(
            (
                (index, result)
                for index, result in self._last_test_results
                if index == self._selected_frame_index
                and result.state is VisualTargetTrackingState.CONFIRMED
                and result.candidate is not None
            ),
            None,
        )
        if selected is None or selected[1].candidate is None:
            self._set_status("Choose a confirmed fresh-test frame first.", True)
            return
        index, result = selected
        candidate = result.candidate
        annotation = BurstAnnotation(
            frame_index=index,
            target_box=PixelBox(
                candidate.x,
                candidate.y,
                candidate.x + candidate.width,
                candidate.y + candidate.height,
            ),
            provenance="promoted_test",
        ).accept(pinned=False)
        burst = self._burst
        self._run_task(
            "promoted_test",
            lambda: prepare_approved_example(burst, annotation),
        )
        self._set_status("Adding the selected fresh-test appearance…")

    def _return_to_example_capture(self) -> None:
        self._testing_burst = False
        self._discard_current_burst()
        self._pages.setCurrentIndex(0)
        self._set_status(
            "Capture another example burst, mark the target once, and Automadin will "
            "add useful new appearances to everything it already learned."
        )
        self._update_actions()

    def _return_to_matching_settings(self) -> None:
        self._pages.setCurrentIndex(1)
        self._set_status(
            "Check whether the target rotates or changes size, then return to the test."
        )
        self._update_actions()

    def _build_profile(self, *, require_name: bool) -> VisualTargetProfile:
        name = self._name.text().strip()
        if require_name and not name:
            raise ValueError("Give this target a short name before finishing.")
        search_mode = "fixed_region" if self._search.currentIndex() else "full_surface"
        if search_mode == "fixed_region" and self._search_region is None:
            raise ValueError("Set a search area first, or search the whole screen.")
        safe_point_state = self._reconcile_safe_point()
        self._refresh_safe_point_status(safe_point_state)
        if safe_point_state == "missing":
            raise ValueError(
                "No safe click point overlaps every learned appearance. Correct an "
                "inaccurate foreground mask or remove an incorrect appearance."
            )
        for example in self._positive:
            try:
                validate_example_safe_point(example, self._safe_point)
            except VisualTargetExampleError as exc:
                raise ValueError(
                    "Choose a safe click point that stays on the foreground in every "
                    "saved target appearance."
                ) from exc
        return VisualTargetProfile(
            profile_id=(self._existing_profile_id if hasattr(self, "_existing_profile_id") else str(uuid4())), name=name or "Fresh test target",
            variation_policy={"appearance": ("same", "changes_slightly", "animated")[self._appearance.currentIndex()], "rotation": ("none", "some", "any_angle")[self._rotation.currentIndex()], "size": ("same", "may_change")[self._size.currentIndex()], "movement": ("stationary", "moves", "moves_quickly")[self._movement.currentIndex()]},
            search_policy={"mode": search_mode, "region": self._search_region},
            tracking_policy={"mode": "confirm" if self._require_confirm.isChecked() else "immediate"},
            click_policy={"mode": "lead" if self._click.currentIndex() else "current_position", "safe_point": self._safe_point},
            positive_examples=list(self._positive), negative_examples=list(self._negative),
        )

    def accept(self) -> None:
        if not self._fresh_test_ready:
            self._set_status(
                "Capture a fresh check and reach Ready to use before finishing.",
                True,
            )
            self._pages.setCurrentIndex(self._pages.count() - 1)
            self._update_actions()
            return
        try:
            profile = self._build_profile(require_name=True)
            if not profile.positive_examples:
                raise ValueError("Keep at least one target crop before finishing.")
        except ValueError as exc:
            self._set_status(str(exc), True)
            return
        self._draft = VisualTargetProfileDraft(profile)
        self._clear_transient_data()
        super().accept()

    def _open_falling_editor(self) -> None:
        from automadin.ui.falling_target_editor import FallingTargetEditor

        if self._tasks or self._operation_id is not None:
            self._set_status("Wait for the current teaching operation to finish first.", True)
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Teach Falling Target")
        dialog.resize(980, 720)
        editor = FallingTargetEditor(self._device_selector, self._existing_for_falling, parent=dialog)
        QVBoxLayout(dialog).addWidget(editor)
        profiles = []
        def finish(profile):
            profiles.append(profile)
            dialog.accept()
        editor.saved.connect(finish)
        editor.cancelled.connect(dialog.reject)
        try:
            dialog.exec()
        finally:
            editor.shutdown()
            dialog.deleteLater()
        if profiles:
            self._clear_transient_data()
            self._draft = VisualTargetProfileDraft(profiles[0])
            QDialog.accept(self)

    def _accept_falling(self, profile: VisualTargetProfile) -> None:
        self._draft = VisualTargetProfileDraft(profile)
        self._falling_editor.shutdown()
        QDialog.accept(self)

    def reject(self) -> None:
        if self._falling_editor is not None:
            self._falling_editor.shutdown()
            QDialog.reject(self)
            return
        if self._tasks:
            self._set_status("Please wait for the current image processing step to finish before closing.", True)
            return
        self._clear_transient_data()
        super().reject()

    def closeEvent(self, event) -> None:
        if self._falling_editor is not None:
            self._falling_editor.shutdown()
            event.accept()
            return
        if self._tasks:
            self._set_status("Please wait for the current image processing step to finish before closing.", True)
            event.ignore()
            return
        self._clear_transient_data()
        super().closeEvent(event)

    def _clear_transient_data(self) -> None:
        if self._burst_controller is not None and self._operation_id is not None:
            self._burst_controller.cancel(self._operation_id)
        self._operation_id = None
        self._discard_current_burst()

    def _discard_current_burst(self) -> None:
        self._burst = None
        self._annotations.clear()
        self._teaching_review = TeachingBurstReview.empty()
        self._test_review = TeachingBurstReview.empty()
        self._selected_frame_index = 0
        self._prepared_by_frame.clear()
        self._active_burst_example_ids.clear()
        self._pending_new_burst = False
        self._last_test_results = ()
        self._fresh_test_ready = False
        self._promote_test.setEnabled(False)
        self._screenshot.clear_screenshot()
        self._filmstrip.clear_frames()
        self._continue_without_review.setVisible(False)
        self._test_filmstrip.clear_frames()
        self._test_filmstrip.setVisible(False)
        self._test_preview.clear_screenshot()
        self._test_preview.setVisible(False)
        self._test_frame_detail.clear()
        self._test_frame_detail.setVisible(False)
        self._capture_more.setVisible(False)
        self._review_settings.setVisible(False)
        self._safe_point_preview.setVisible(True)
        self._examples.setMaximumHeight(98)
        self._burst_summary.setText("No burst captured yet.")
        self._frame_state.setText("Capture a burst to begin.")

    def _go_back(self) -> None:
        self._pages.setCurrentIndex(max(0, self._pages.currentIndex() - 1))
        self._update_actions()

    def _go_next(self) -> None:
        self._pages.setCurrentIndex(
            min(self._pages.count() - 1, self._pages.currentIndex() + 1)
        )
        self._update_actions()

    def _update_actions(self) -> None:
        controller_busy = (
            self._burst_controller is not None
            and self._burst_controller.is_busy
        )
        busy = self._operation_id is not None or bool(self._tasks) or controller_busy
        capturing = self._operation_id is not None
        self._capture.setEnabled(capturing or not busy)
        if capturing:
            self._capture.setText("Cancel capture")
        else:
            self._capture.setText(
                "Add another 3-second burst"
                if self._positive
                else "Capture 3-second burst"
            )
        self._continue_without_review.setVisible(self._pending_new_burst)
        self._continue_without_review.setEnabled(self._pending_new_burst and not busy)
        selected_frame = self._teaching_review.selected_item
        stage = self._teaching_review.stage
        show_seed = stage is TeachingBurstStage.READY_TO_ANALYZE
        self._use_target.setVisible(show_seed)
        self._use_target.setEnabled(show_seed and not busy)
        show_review_actions = stage is TeachingBurstStage.REVIEW and selected_frame is not None
        can_use = (
            show_review_actions
            and selected_frame.annotation is not None
            and selected_frame.status
            in {TeachingFrameStatus.FOUND, TeachingFrameStatus.REVIEW}
        )
        self._use_appearance.setVisible(can_use)
        self._use_appearance.setEnabled(can_use and not busy)
        can_remove = (
            show_review_actions
            and selected_frame.status
            in {
                TeachingFrameStatus.STARTING_EXAMPLE,
                TeachingFrameStatus.USED,
            }
        )
        self._remove_appearance.setVisible(can_remove)
        self._remove_appearance.setEnabled(can_remove and not busy)
        can_correct = show_review_actions and selected_frame.annotation is not None
        self._correct_outline.setVisible(can_correct)
        self._correct_outline.setEnabled(can_correct and not busy)
        can_reject = (
            show_review_actions
            and selected_frame.annotation is not None
            and selected_frame.status is not TeachingFrameStatus.STARTING_EXAMPLE
        )
        self._not_target.setVisible(can_reject)
        self._not_target.setEnabled(can_reject and not busy)
        show_next_review = (
            stage is TeachingBurstStage.REVIEW
            and self._teaching_review.unresolved_review_count > 0
        )
        self._next_review.setVisible(show_next_review)
        self._next_review.setEnabled(show_next_review and not busy)
        self._set_search_area.setEnabled(not busy and self._burst is not None)
        selected_example = self._examples.currentItem()
        self._remove_example.setEnabled(
            not busy
            and selected_example is not None
            and isinstance(
                selected_example.data(Qt.ItemDataRole.UserRole),
                VisualTargetExample,
            )
        )
        self._test.setEnabled(not busy and bool(self._positive))
        self._promote_test.setEnabled(
            not busy
            and (selected_test := self._selected_test_result()) is not None
            and selected_test.state is VisualTargetTrackingState.CONFIRMED
            and selected_test.candidate is not None
        )
        self._back.setVisible(self._pages.currentIndex() > 0)
        self._next.setVisible(self._pages.currentIndex() < self._pages.count() - 1)
        self._next.setEnabled(
            not busy
            and (
                self._pages.currentIndex() != 0
                or bool(self._positive)
            )
        )
        self._save.setVisible(self._pages.currentIndex() == self._pages.count() - 1)
        self._save.setEnabled(not busy and self._fresh_test_ready)

    def _set_status(self, message: str, error: bool = False) -> None:
        self._status.setText(message)
        self._status.setStyleSheet(f"color: {COLORS['error'] if error else COLORS['text_secondary']};")
