"""Accessible multi-frame filmstrip for visual-target teaching and testing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QAbstractItemView, QListView, QListWidget, QListWidgetItem

from automadin.services.capture_burst import CaptureBurstFrame
from automadin.ui.theme import COLORS
from automadin.ui.visual_target_teaching_model import (
    TeachingBurstReview,
    TeachingFrameItem,
    TeachingFrameStatus,
)


_STATUS_ICON = {
    TeachingFrameStatus.STARTING_EXAMPLE: "◆",
    TeachingFrameStatus.USED: "✓",
    TeachingFrameStatus.FOUND: "○",
    TeachingFrameStatus.REVIEW: "!",
    TeachingFrameStatus.NOT_TARGET: "×",
    TeachingFrameStatus.NOT_FOUND: "—",
    TeachingFrameStatus.TOO_SLOW: "!",
}


def _status_color(status: TeachingFrameStatus) -> str:
    return {
        TeachingFrameStatus.STARTING_EXAMPLE: COLORS["accent"],
        TeachingFrameStatus.USED: COLORS["status_success"],
        TeachingFrameStatus.FOUND: COLORS["cyan"],
        TeachingFrameStatus.REVIEW: COLORS["status_warning"],
        TeachingFrameStatus.NOT_TARGET: COLORS["status_error"],
        TeachingFrameStatus.NOT_FOUND: COLORS["text_tertiary"],
        TeachingFrameStatus.TOO_SLOW: COLORS["status_warning"],
    }[status]


class VisualTargetBurstFilmstrip(QListWidget):
    """Render one active burst as horizontally navigable stateful thumbnails."""

    frame_selected = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("visualTargetBurstFilmstrip")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(False)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setIconSize(QSize(128, 72))
        self.setGridSize(QSize(148, 112))
        self.setMinimumHeight(122)
        self.setMaximumHeight(132)
        self.currentItemChanged.connect(self._on_current_item_changed)

    def set_review(
        self,
        review: TeachingBurstReview,
        frames: Sequence[CaptureBurstFrame],
        *,
        status_labels: Mapping[TeachingFrameStatus, str] | None = None,
    ) -> None:
        if len(frames) != review.frame_count:
            raise ValueError("filmstrip frames do not match the teaching review")
        with QSignalBlocker(self):
            self.clear()
            for frame_item, frame in zip(review.items, frames, strict=True):
                status_label = (
                    status_labels.get(frame_item.status, frame_item.status_label)
                    if status_labels is not None
                    else frame_item.status_label
                )
                item = QListWidgetItem(
                    self._thumbnail(frame.png_bytes, frame_item),
                    f"{_STATUS_ICON[frame_item.status]} Frame {frame_item.frame_index + 1}\n"
                    f"{status_label}",
                )
                item.setData(Qt.ItemDataRole.UserRole, frame_item.frame_index)
                accessible = (
                    f"Frame {frame_item.frame_index + 1} of {review.frame_count}, "
                    f"{status_label.lower()}"
                )
                item.setData(Qt.ItemDataRole.AccessibleTextRole, accessible)
                item.setToolTip(accessible)
                item.setForeground(QColor(_status_color(frame_item.status)))
                self.addItem(item)
            if self.count():
                self.setCurrentRow(review.selected_frame_index)
                self.scrollToItem(self.currentItem())

    def set_thumbnail_metrics(
        self,
        *,
        icon_size: QSize,
        grid_size: QSize,
        height: int,
    ) -> None:
        """Set readable thumbnail sizing for the surrounding workflow."""
        if min(icon_size.width(), icon_size.height(), grid_size.width(), grid_size.height(), height) <= 0:
            raise ValueError("filmstrip thumbnail metrics must be positive")
        self.setIconSize(icon_size)
        self.setGridSize(grid_size)
        self.setMinimumHeight(height)
        self.setMaximumHeight(height)

    def clear_frames(self) -> None:
        self.clear()

    def select_frame(self, frame_index: int) -> None:
        if not 0 <= frame_index < self.count():
            raise ValueError("frame index is outside the filmstrip")
        self.setCurrentRow(frame_index)
        self.scrollToItem(self.currentItem())

    @Slot(QListWidgetItem, QListWidgetItem)
    def _on_current_item_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        if current is None:
            return
        frame_index = current.data(Qt.ItemDataRole.UserRole)
        if isinstance(frame_index, int):
            self.frame_selected.emit(frame_index)

    @staticmethod
    def _thumbnail(png_bytes: bytes, frame_item: TeachingFrameItem) -> QIcon:
        pixmap = QPixmap()
        pixmap.loadFromData(png_bytes, "PNG")
        if pixmap.isNull():
            return QIcon()
        annotation = frame_item.annotation
        if annotation is not None:
            painter = QPainter(pixmap)
            pen = QPen(QColor(_status_color(frame_item.status)), 3)
            painter.setPen(pen)
            box = annotation.target_box
            painter.drawRect(box.left, box.top, box.width, box.height)
            painter.end()
        return QIcon(
            pixmap.scaled(
                QSize(128, 72),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
