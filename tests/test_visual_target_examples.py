from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.models.visual_target_profile import VisualTargetExample
from automadin.services.capture_burst import CaptureBurst, CaptureBurstFrame
from automadin.services.screen_capture import (
    CaptureCoordinateSpace,
    CaptureSource,
    CaptureSourceKind,
)
from automadin.services.visual_target_examples import (
    BurstAnnotation,
    PixelBox,
    VisualTargetExampleError,
    correct_example_mask,
    prepare_approved_example,
    propose_tracked_annotations,
    select_representative_poses,
    suggest_shared_safe_point,
    validate_example_safe_point,
)


def _png(image: np.ndarray) -> bytes:
    encoded, payload = cv2.imencode(".png", image)
    assert encoded
    return bytes(payload)


def _target_frame(x: int = 16) -> bytes:
    image = np.full((64, 80, 3), 40, dtype=np.uint8)
    cv2.circle(image, (x + 8, 30), 8, (230, 80, 30), thickness=-1)
    cv2.line(image, (x + 4, 26), (x + 12, 34), (255, 255, 255), thickness=2)
    return _png(image)


def _burst(*positions: int) -> CaptureBurst:
    source = CaptureSource(
        kind=CaptureSourceKind.ANDROID,
        identifier="synthetic-device",
        label="Synthetic device",
        coordinate_space=CaptureCoordinateSpace.ANDROID_DISPLAY,
        session_id="synthetic-session",
        session_token=1,
    )
    return CaptureBurst(
        source=source,
        started_at_monotonic=10.0,
        frames=tuple(
            CaptureBurstFrame(
                png_bytes=_target_frame(position),
                width=80,
                height=64,
                captured_at_monotonic=10.0 + index * 0.2,
            )
            for index, position in enumerate(positions)
        ),
    )


def test_tracking_proposals_follow_a_seed_and_remain_editable() -> None:
    burst = _burst(8, 24, 40)
    seed = BurstAnnotation(0, PixelBox(8, 22, 24, 38), "manual", accepted=True)

    proposals = propose_tracked_annotations(burst, seed)

    assert [proposal.frame_index for proposal in proposals] == [0, 1, 2]
    assert proposals[0].accepted
    assert proposals[1].provenance == "tracked"
    assert proposals[1].confidence is not None and proposals[1].confidence > 0.9
    assert proposals[1].target_box.left == pytest.approx(24, abs=1)
    corrected = proposals[1].with_box(PixelBox(23, 21, 39, 37)).accept(pinned=True)
    assert corrected.provenance == "manual"
    assert corrected.accepted and corrected.pinned


def test_approved_example_is_cropped_masked_and_gets_safe_foreground_point() -> None:
    burst = _burst(16)
    annotation = BurstAnnotation(
        0,
        PixelBox(16, 22, 32, 38),
        "manual",
        accepted=True,
        pinned=True,
    )

    prepared = prepare_approved_example(burst, annotation, context_padding_fraction=0.2)

    crop = cv2.imdecode(np.frombuffer(prepared.example.png_bytes, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    mask = cv2.imdecode(np.frombuffer(prepared.example.mask_png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    assert crop is not None and mask is not None
    assert crop.shape[:2] == mask.shape
    assert crop.shape[2] == 4
    assert crop[0, 0, 3] == 0
    assert 0.005 < prepared.mask_coverage < 0.95
    assert mask[round(prepared.suggested_safe_point[1] * (mask.shape[0] - 1)), round(prepared.suggested_safe_point[0] * (mask.shape[1] - 1))] > 0
    assert prepared.example.pinned
    assert prepared.example.observed_at_offset_ms == 0


def test_automatic_mask_never_promotes_context_padding_to_foreground() -> None:
    image = np.full((64, 80, 3), 40, dtype=np.uint8)
    rng = np.random.default_rng(7)
    image[17:47, 21:59] = rng.integers(20, 180, (30, 38, 3), dtype=np.uint8)
    cv2.circle(image, (40, 32), 8, (245, 245, 245), thickness=-1)
    source = _burst(16).source
    burst = CaptureBurst(
        source=source,
        started_at_monotonic=10.0,
        frames=(
            CaptureBurstFrame(
                png_bytes=_png(image),
                width=80,
                height=64,
                captured_at_monotonic=10.0,
            ),
        ),
    )
    prepared = prepare_approved_example(
        burst,
        BurstAnnotation(
            0,
            PixelBox(30, 22, 51, 43),
            "manual",
            accepted=True,
        ),
        context_padding_fraction=0.2,
    )
    mask = cv2.imdecode(
        np.frombuffer(prepared.example.mask_png_bytes, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )

    assert mask is not None
    assert not np.any(mask[0])
    assert not np.any(mask[-1])
    assert not np.any(mask[:, 0])
    assert not np.any(mask[:, -1])


def test_outside_safe_click_point_requires_explicit_confirmation() -> None:
    burst = _burst(16)
    annotation = BurstAnnotation(0, PixelBox(16, 22, 32, 38), "manual", accepted=True)

    with pytest.raises(VisualTargetExampleError, match="accepted foreground"):
        prepare_approved_example(
            burst,
            annotation,
            context_padding_fraction=0.2,
            safe_click_point=(0.0, 0.0),
        )

    confirmed = prepare_approved_example(
        burst,
        annotation,
        context_padding_fraction=0.2,
        safe_click_point=(0.0, 0.0),
        allow_outside_mask=True,
    )
    assert confirmed.suggested_safe_point == (0.0, 0.0)


def test_shared_safe_point_maximizes_common_foreground_clearance() -> None:
    circle = _example("circle")
    rectangle = _example("rectangle")

    point = suggest_shared_safe_point([circle, rectangle])

    assert point is not None
    assert validate_example_safe_point(circle, point) == point
    assert validate_example_safe_point(rectangle, point) == point


def test_shared_safe_point_reports_when_masks_do_not_overlap() -> None:
    first = _example("circle")
    left_mask = np.zeros((24, 24), dtype=np.uint8)
    right_mask = np.zeros((24, 24), dtype=np.uint8)
    cv2.rectangle(left_mask, (1, 6), (8, 18), 255, thickness=-1)
    cv2.rectangle(right_mask, (15, 6), (22, 18), 255, thickness=-1)

    assert suggest_shared_safe_point(
        [
            replace(first, mask_png_bytes=_png(left_mask)),
            replace(
                first,
                example_id=str(uuid4()),
                mask_png_bytes=_png(right_mask),
            ),
        ]
    ) is None


def test_mask_correction_uses_bounded_foreground_and_background_brushes() -> None:
    prepared = prepare_approved_example(
        _burst(16),
        BurstAnnotation(
            0,
            PixelBox(16, 22, 32, 38),
            "manual",
            accepted=True,
        ),
        context_padding_fraction=0.2,
    )
    original = cv2.imdecode(
        np.frombuffer(prepared.example.mask_png_bytes, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )
    painted = correct_example_mask(
        prepared.example,
        (0.1, 0.1),
        foreground=True,
    )
    painted_mask = cv2.imdecode(
        np.frombuffer(painted.mask_png_bytes, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )
    erased = correct_example_mask(
        painted,
        (0.1, 0.1),
        foreground=False,
    )
    erased_mask = cv2.imdecode(
        np.frombuffer(erased.mask_png_bytes, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )

    assert all(item is not None for item in (original, painted_mask, erased_mask))
    assert np.count_nonzero(painted_mask) > np.count_nonzero(original)
    assert np.count_nonzero(erased_mask) < np.count_nonzero(painted_mask)


def test_corrected_mask_is_accepted_only_when_it_matches_crop_and_is_safe() -> None:
    burst = _burst(16)
    annotation = BurstAnnotation(0, PixelBox(16, 22, 32, 38), "manual", accepted=True)
    corrected_mask = np.zeros((22, 22), dtype=np.uint8)
    cv2.circle(corrected_mask, (11, 11), 6, 255, thickness=-1)

    prepared = prepare_approved_example(
        burst,
        annotation,
        context_padding_fraction=0.2,
        corrected_mask_png_bytes=_png(corrected_mask),
    )

    assert prepared.mask_coverage == pytest.approx(float(np.count_nonzero(corrected_mask)) / corrected_mask.size)


def _example(shape: str, *, pinned: bool = False) -> VisualTargetExample:
    image = np.full((24, 24, 3), 40, dtype=np.uint8)
    mask = np.zeros((24, 24), dtype=np.uint8)
    if shape == "circle":
        cv2.circle(image, (12, 12), 7, (220, 80, 30), thickness=-1)
        cv2.circle(mask, (12, 12), 7, 255, thickness=-1)
    else:
        cv2.rectangle(image, (5, 7), (19, 17), (220, 80, 30), thickness=-1)
        cv2.rectangle(mask, (5, 7), (19, 17), 255, thickness=-1)
    return VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(image),
        mask_png_bytes=_png(mask),
        source_width=24,
        source_height=24,
        target_box=(0.0, 0.0, 1.0, 1.0),
        pinned=pinned,
    )


def test_representative_pose_selection_is_deterministic_and_preserves_pins() -> None:
    pinned = _example("circle", pinned=True)
    duplicate = _example("circle")
    distinct = _example("rectangle")
    selection = select_representative_poses([pinned, duplicate, distinct], max_unpinned=1)

    assert pinned in selection.retained
    assert len(selection.retained) == 2
    assert len(selection.discarded_example_ids) == 1

    rerun = select_representative_poses([pinned, duplicate, distinct], max_unpinned=1)
    assert rerun == selection


def test_representative_pose_selection_rejects_duplicate_ids() -> None:
    first = _example("circle")
    duplicate_id = replace(first, png_bytes=_example("rectangle").png_bytes)

    with pytest.raises(VisualTargetExampleError, match="unique"):
        select_representative_poses([first, duplicate_id])
