from __future__ import annotations

import pytest

from automadin.services.visual_target_examples import BurstAnnotation, PixelBox
from automadin.ui.visual_target_teaching_model import (
    TeachingBurstStage,
    TeachingFrameStatus,
    TeachingBurstReview,
)


def _annotation(frame_index: int, *, provenance: str = "tracked") -> BurstAnnotation:
    return BurstAnnotation(
        frame_index=frame_index,
        target_box=PixelBox(10, 10, 30, 30),
        provenance=provenance,
        confidence=0.9,
    )


def test_captured_burst_selects_middle_frame_and_requires_one_mark() -> None:
    review = TeachingBurstReview.captured("burst-1", 9)

    assert review.stage is TeachingBurstStage.NEEDS_MARK
    assert review.selected_frame_index == 4
    assert all(item.status is TeachingFrameStatus.NOT_FOUND for item in review.items)

    marked = review.with_seed(_annotation(4, provenance="manual"))

    assert marked.stage is TeachingBurstStage.READY_TO_ANALYZE
    assert marked.selected_item is not None
    assert marked.selected_item.status is TeachingFrameStatus.STARTING_EXAMPLE
    assert not marked.selected_item.user_pinned


def test_analysis_distinguishes_used_found_review_and_not_found_frames() -> None:
    review = TeachingBurstReview.captured("burst-1", 5).with_seed(
        _annotation(2, provenance="manual")
    )

    analyzed = review.analyzing().with_analysis(
        [_annotation(0), _annotation(1), _annotation(2, provenance="manual"), _annotation(4)],
        retained_frame_indices={0, 2},
        review_frame_indices={4},
    )

    assert analyzed.stage is TeachingBurstStage.REVIEW
    assert [item.status for item in analyzed.items] == [
        TeachingFrameStatus.USED,
        TeachingFrameStatus.FOUND,
        TeachingFrameStatus.STARTING_EXAMPLE,
        TeachingFrameStatus.NOT_FOUND,
        TeachingFrameStatus.REVIEW,
    ]
    assert analyzed.found_count == 4
    assert analyzed.used_count == 2
    assert analyzed.unresolved_review_count == 1
    assert analyzed.selected_frame_index == 4


def test_explicit_frame_decisions_are_not_inferred_from_selection() -> None:
    review = (
        TeachingBurstReview.captured("burst-1", 3)
        .with_seed(_annotation(1, provenance="manual"))
        .with_analysis(
            [_annotation(0), _annotation(1, provenance="manual"), _annotation(2)],
            retained_frame_indices={1},
        )
        .select_frame(2)
    )

    assert review.selected_item is not None
    assert review.selected_item.status is TeachingFrameStatus.FOUND

    used = review.use_selected_appearance()
    assert used.selected_item is not None
    assert used.selected_item.status is TeachingFrameStatus.USED
    assert not used.selected_item.user_pinned

    rejected = used.reject_selected_candidate()
    assert rejected.selected_item is not None
    assert rejected.selected_item.status is TeachingFrameStatus.NOT_TARGET
    assert rejected.selected_item.user_excluded


def test_only_starting_example_cannot_be_removed() -> None:
    review = TeachingBurstReview.captured("burst-1", 1).with_seed(
        _annotation(0, provenance="manual")
    )

    with pytest.raises(ValueError, match="at least one"):
        review.remove_selected_appearance()


def test_next_review_wraps_after_current_frame() -> None:
    review = (
        TeachingBurstReview.captured("burst-1", 4)
        .with_seed(_annotation(1, provenance="manual"))
        .with_analysis(
            [_annotation(0), _annotation(1, provenance="manual"), _annotation(3)],
            retained_frame_indices={1},
            review_frame_indices={0, 3},
        )
        .select_frame(3)
    )

    assert review.next_review_frame() == 0


def test_stale_or_out_of_range_analysis_is_rejected() -> None:
    review = TeachingBurstReview.captured("burst-1", 2).with_seed(
        _annotation(0, provenance="manual")
    )

    with pytest.raises(ValueError, match="outside"):
        review.with_analysis([_annotation(2)], retained_frame_indices=set())
