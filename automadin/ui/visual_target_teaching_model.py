"""Qt-free presentation state for one active visual-target teaching burst."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Iterable

from automadin.services.visual_target_examples import BurstAnnotation


class TeachingBurstStage(str, Enum):
    EMPTY = "empty"
    CAPTURING = "capturing"
    NEEDS_MARK = "needs_mark"
    READY_TO_ANALYZE = "ready_to_analyze"
    ANALYZING = "analyzing"
    REVIEW = "review"
    FINALIZING = "finalizing"
    FAILED = "failed"


class TeachingFrameStatus(str, Enum):
    STARTING_EXAMPLE = "starting_example"
    USED = "used"
    FOUND = "found"
    REVIEW = "review"
    NOT_TARGET = "not_target"
    NOT_FOUND = "not_found"
    TOO_SLOW = "too_slow"


_STATUS_LABELS = {
    TeachingFrameStatus.STARTING_EXAMPLE: "Learned",
    TeachingFrameStatus.USED: "Learned",
    TeachingFrameStatus.FOUND: "Found",
    TeachingFrameStatus.REVIEW: "Check",
    TeachingFrameStatus.NOT_TARGET: "Not the target",
    TeachingFrameStatus.NOT_FOUND: "Not seen",
    TeachingFrameStatus.TOO_SLOW: "Could not check in time",
}


@dataclass(frozen=True, slots=True)
class TeachingFrameItem:
    frame_index: int
    annotation: BurstAnnotation | None = None
    status: TeachingFrameStatus = TeachingFrameStatus.NOT_FOUND
    user_pinned: bool = False
    user_excluded: bool = False

    @property
    def status_label(self) -> str:
        return _STATUS_LABELS[self.status]


@dataclass(frozen=True, slots=True)
class TeachingBurstReview:
    burst_id: str
    stage: TeachingBurstStage
    frame_count: int
    selected_frame_index: int
    items: tuple[TeachingFrameItem, ...]

    @classmethod
    def empty(cls) -> TeachingBurstReview:
        return cls("", TeachingBurstStage.EMPTY, 0, 0, ())

    @classmethod
    def captured(cls, burst_id: str, frame_count: int) -> TeachingBurstReview:
        if not burst_id.strip():
            raise ValueError("burst_id is required")
        if frame_count <= 0:
            raise ValueError("frame_count must be positive")
        return cls(
            burst_id=burst_id,
            stage=TeachingBurstStage.NEEDS_MARK,
            frame_count=frame_count,
            selected_frame_index=frame_count // 2,
            items=tuple(TeachingFrameItem(index) for index in range(frame_count)),
        )

    @property
    def selected_item(self) -> TeachingFrameItem | None:
        if not self.items:
            return None
        return self.items[self.selected_frame_index]

    @property
    def found_count(self) -> int:
        return sum(
            item.annotation is not None
            and item.status is not TeachingFrameStatus.NOT_TARGET
            for item in self.items
        )

    @property
    def used_count(self) -> int:
        return sum(
            item.status
            in {TeachingFrameStatus.STARTING_EXAMPLE, TeachingFrameStatus.USED}
            for item in self.items
        )

    @property
    def unresolved_review_count(self) -> int:
        return sum(item.status is TeachingFrameStatus.REVIEW for item in self.items)

    def select_frame(self, frame_index: int) -> TeachingBurstReview:
        self._validate_frame_index(frame_index)
        return replace(self, selected_frame_index=frame_index)

    def with_seed(self, annotation: BurstAnnotation) -> TeachingBurstReview:
        self._validate_annotation(annotation)
        items = list(self.items)
        items[annotation.frame_index] = TeachingFrameItem(
            frame_index=annotation.frame_index,
            annotation=annotation,
            status=TeachingFrameStatus.STARTING_EXAMPLE,
            user_pinned=False,
        )
        return replace(
            self,
            stage=TeachingBurstStage.READY_TO_ANALYZE,
            selected_frame_index=annotation.frame_index,
            items=tuple(items),
        )

    def analyzing(self) -> TeachingBurstReview:
        if self.stage is not TeachingBurstStage.READY_TO_ANALYZE:
            raise ValueError("a marked target is required before analysis")
        return replace(self, stage=TeachingBurstStage.ANALYZING)

    def with_analysis(
        self,
        annotations: Iterable[BurstAnnotation],
        *,
        retained_frame_indices: Iterable[int],
        review_frame_indices: Iterable[int] = (),
    ) -> TeachingBurstReview:
        if self.stage not in {
            TeachingBurstStage.READY_TO_ANALYZE,
            TeachingBurstStage.ANALYZING,
        }:
            raise ValueError("analysis does not apply to the current teaching stage")
        by_frame: dict[int, BurstAnnotation] = {}
        for annotation in annotations:
            self._validate_annotation(annotation)
            if annotation.frame_index in by_frame:
                raise ValueError("analysis returned more than one result for a frame")
            by_frame[annotation.frame_index] = annotation
        retained = set(retained_frame_indices)
        review = set(review_frame_indices)
        for frame_index in retained | review:
            self._validate_frame_index(frame_index)
        if not retained.issubset(by_frame):
            raise ValueError("retained frames must have target annotations")
        if not review.issubset(by_frame):
            raise ValueError("review frames must have target annotations")

        seed_indices = {
            item.frame_index
            for item in self.items
            if item.status is TeachingFrameStatus.STARTING_EXAMPLE
        }
        items: list[TeachingFrameItem] = []
        for frame_index in range(self.frame_count):
            annotation = by_frame.get(frame_index)
            if annotation is None:
                items.append(TeachingFrameItem(frame_index))
            elif frame_index in seed_indices:
                items.append(
                    TeachingFrameItem(
                        frame_index,
                        annotation,
                        TeachingFrameStatus.STARTING_EXAMPLE,
                        user_pinned=False,
                    )
                )
            elif frame_index in review:
                items.append(
                    TeachingFrameItem(
                        frame_index,
                        annotation,
                        TeachingFrameStatus.REVIEW,
                    )
                )
            elif frame_index in retained:
                items.append(
                    TeachingFrameItem(
                        frame_index,
                        annotation,
                        TeachingFrameStatus.USED,
                    )
                )
            else:
                items.append(
                    TeachingFrameItem(
                        frame_index,
                        annotation,
                        TeachingFrameStatus.FOUND,
                    )
                )

        first_review = next(
            (
                item.frame_index
                for item in items
                if item.status is TeachingFrameStatus.REVIEW
            ),
            self.selected_frame_index,
        )
        return replace(
            self,
            stage=TeachingBurstStage.REVIEW,
            selected_frame_index=first_review,
            items=tuple(items),
        )

    def use_selected_appearance(self) -> TeachingBurstReview:
        item = self.selected_item
        if item is None or item.annotation is None:
            raise ValueError("the selected frame has no target appearance")
        replacement = replace(
            item,
            status=TeachingFrameStatus.USED,
            user_pinned=False,
            user_excluded=False,
        )
        return self._replace_selected(replacement)

    def remove_selected_appearance(self) -> TeachingBurstReview:
        item = self.selected_item
        if item is None or item.annotation is None:
            raise ValueError("the selected frame has no target appearance")
        if (
            item.status is TeachingFrameStatus.STARTING_EXAMPLE
            and self.used_count <= 1
        ):
            raise ValueError("keep at least one target appearance")
        replacement = replace(
            item,
            status=TeachingFrameStatus.FOUND,
            user_pinned=False,
            user_excluded=True,
        )
        return self._replace_selected(replacement)

    def reject_selected_candidate(self) -> TeachingBurstReview:
        item = self.selected_item
        if item is None or item.annotation is None:
            raise ValueError("the selected frame has no candidate to reject")
        replacement = replace(
            item,
            status=TeachingFrameStatus.NOT_TARGET,
            user_pinned=False,
            user_excluded=True,
        )
        return self._replace_selected(replacement)

    def replace_selected_annotation(
        self,
        annotation: BurstAnnotation,
        *,
        use_appearance: bool,
    ) -> TeachingBurstReview:
        self._validate_annotation(annotation)
        if annotation.frame_index != self.selected_frame_index:
            raise ValueError("the corrected annotation must belong to the selected frame")
        replacement = TeachingFrameItem(
            frame_index=annotation.frame_index,
            annotation=annotation,
            status=(
                TeachingFrameStatus.USED
                if use_appearance
                else TeachingFrameStatus.FOUND
            ),
            user_pinned=False,
        )
        return self._replace_selected(replacement)

    def with_retained_frames(
        self,
        retained_frame_indices: Iterable[int],
    ) -> TeachingBurstReview:
        """Reflect global curation without changing semantic user decisions."""
        retained = set(retained_frame_indices)
        for frame_index in retained:
            self._validate_frame_index(frame_index)
        items: list[TeachingFrameItem] = []
        for item in self.items:
            if item.annotation is None or item.status in {
                TeachingFrameStatus.REVIEW,
                TeachingFrameStatus.NOT_TARGET,
                TeachingFrameStatus.NOT_FOUND,
                TeachingFrameStatus.TOO_SLOW,
            }:
                items.append(item)
                continue
            items.append(
                replace(
                    item,
                    status=(
                        TeachingFrameStatus.USED
                        if item.frame_index in retained
                        else TeachingFrameStatus.FOUND
                    ),
                    user_pinned=False,
                )
            )
        return replace(self, items=tuple(items))

    def next_review_frame(self) -> int | None:
        if not self.items:
            return None
        ordered = (*self.items[self.selected_frame_index + 1 :], *self.items[: self.selected_frame_index + 1])
        return next(
            (
                item.frame_index
                for item in ordered
                if item.status is TeachingFrameStatus.REVIEW
            ),
            None,
        )

    def _replace_selected(self, item: TeachingFrameItem) -> TeachingBurstReview:
        items = list(self.items)
        items[self.selected_frame_index] = item
        return replace(self, items=tuple(items))

    def _validate_annotation(self, annotation: BurstAnnotation) -> None:
        self._validate_frame_index(annotation.frame_index)

    def _validate_frame_index(self, frame_index: int) -> None:
        if not 0 <= frame_index < self.frame_count:
            raise ValueError("frame index is outside the active burst")
