from __future__ import annotations

from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.services import visual_target_matcher
from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.visual_target_matcher import (
    VisualTargetMatcher,
    VisualTargetMatchBudgetError,
    VisualTargetMatchCancelledError,
    VisualTargetMatchState,
    match_visual_target,
)


def _png(image: np.ndarray) -> bytes:
    encoded, payload = cv2.imencode(".png", image)
    assert encoded
    return bytes(payload)


def _target(*, stripe: bool = True, color: tuple[int, int, int] = (225, 90, 30)) -> tuple[np.ndarray, np.ndarray]:
    image = np.zeros((24, 24, 3), dtype=np.uint8)
    mask = np.zeros((24, 24), dtype=np.uint8)
    points = np.array([[4, 5], [19, 12], [4, 19]], dtype=np.int32)
    cv2.fillConvexPoly(image, points, color)
    cv2.fillConvexPoly(mask, points, 255)
    if stripe:
        cv2.line(image, (8, 8), (8, 16), (255, 255, 255), thickness=2)
    return image, mask


def _paste(scene: np.ndarray, image: np.ndarray, mask: np.ndarray, x: int, y: int) -> None:
    height, width = image.shape[:2]
    region = scene[y:y + height, x:x + width]
    region[mask > 0] = image[mask > 0]


def _profile(
    *,
    rotation: str = "none",
    size: str = "same",
    confirmation: str = "immediate",
    negatives: list[VisualTargetExample] | None = None,
) -> VisualTargetProfile:
    image, mask = _target()
    example = VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(image),
        mask_png_bytes=_png(mask),
        source_width=100,
        source_height=80,
        target_box=(0.0, 0.0, 0.24, 0.3),
    )
    return VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Target",
        variation_policy={"rotation": rotation, "size": size},
        tracking_policy={"mode": confirmation},
        positive_examples=[example],
        negative_examples=negatives or [],
    )


def _oversized_rotating_profile(count: int = 27) -> VisualTargetProfile:
    image, mask = _target()
    examples = [
        VisualTargetExample(
            example_id=str(uuid4()),
            png_bytes=_png(image),
            mask_png_bytes=_png(mask),
            source_width=100,
            source_height=80,
            target_box=(0.0, 0.0, 0.24, 0.3),
            pinned=True,
        )
        for _index in range(count)
    ]
    return VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Oversized rotating target",
        variation_policy={"rotation": "any_angle", "size": "same"},
        tracking_policy={"mode": "immediate"},
        positive_examples=examples,
    )


def _scene(*placements: tuple[np.ndarray, np.ndarray, int, int]) -> bytes:
    image = np.full((80, 100, 3), 20, dtype=np.uint8)
    for target, mask, x, y in placements:
        _paste(image, target, mask, x, y)
    return _png(image)


def test_masked_pose_matcher_accepts_stationary_target() -> None:
    target, mask = _target()

    result = match_visual_target(_scene((target, mask, 18, 28)), _profile())

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None
    assert result.candidate.x == pytest.approx(18, abs=3)
    assert result.candidate.y == pytest.approx(28, abs=3)


def test_matcher_returns_pending_confirmation_without_clicking() -> None:
    target, mask = _target()

    result = match_visual_target(
        _scene((target, mask, 18, 28)),
        _profile(confirmation="confirm"),
    )

    assert result.state is VisualTargetMatchState.PENDING_CONFIRMATION
    assert result.candidate is not None


def test_matcher_returns_ambiguous_for_two_equally_plausible_targets() -> None:
    target, mask = _target()

    result = match_visual_target(
        _scene((target, mask, 12, 28), (target, mask, 62, 28)),
        _profile(),
    )

    assert result.state is VisualTargetMatchState.AMBIGUOUS
    assert result.candidate is not None and result.runner_up is not None


def test_negative_example_rejects_similar_decoy() -> None:
    negative_image, negative_mask = _target(stripe=False)
    negative = VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(negative_image),
        mask_png_bytes=_png(negative_mask),
        source_width=100,
        source_height=80,
        target_box=(0.0, 0.0, 0.24, 0.3),
    )
    target, mask = _target()
    result = match_visual_target(
        _scene((target, mask, 12, 28), (negative_image, negative_mask, 62, 28)),
        _profile(negatives=[negative]),
    )

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None
    assert result.candidate.x < 45
    assert result.rejected_candidates
    assert any(candidate.x > 45 for candidate in result.rejected_candidates)


def test_rotation_variants_accept_a_rotated_pose() -> None:
    target, mask = _target()
    matrix = cv2.getRotationMatrix2D((12, 12), 45, 1.0)
    matrix[0, 2] += 5
    matrix[1, 2] += 5
    rotated_target = cv2.warpAffine(target, matrix, (34, 34), borderValue=(0, 0, 0))
    rotated_mask = cv2.warpAffine(mask, matrix, (34, 34), borderValue=0)

    result = match_visual_target(
        _scene((rotated_target, rotated_mask, 34, 24)),
        _profile(rotation="some"),
    )

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None
    assert abs(result.candidate.rotation_degrees) in {22.5, 45.0}


def test_scale_variants_accept_a_larger_pose_when_profile_allows_size_change() -> None:
    target, mask = _target()
    larger_target = cv2.resize(target, (32, 32), interpolation=cv2.INTER_LINEAR)
    larger_mask = cv2.resize(mask, (32, 32), interpolation=cv2.INTER_NEAREST)

    result = match_visual_target(
        _scene((larger_target, larger_mask, 34, 24)),
        _profile(size="may_change"),
    )

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None


def test_matcher_reports_absent_and_enforces_cancellation_and_variant_budget() -> None:
    empty = _scene()
    assert match_visual_target(empty, _profile()).state is VisualTargetMatchState.ABSENT

    checks = 0

    def cancelled() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(VisualTargetMatchCancelledError):
        match_visual_target(empty, _profile(), is_cancelled=cancelled)
    with pytest.raises(VisualTargetMatchBudgetError, match="variants"):
        match_visual_target(empty, _profile(rotation="some"), max_variants=1)


def test_operation_matcher_reuses_derived_variants_between_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, mask = _target()
    scene = _scene((target, mask, 18, 28))
    calls = 0
    original = visual_target_matcher._compiled_pose_variants

    def counting_pose_variants(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(
        visual_target_matcher,
        "_compiled_pose_variants",
        counting_pose_variants,
    )
    matcher = VisualTargetMatcher(_profile(rotation="some"))

    assert matcher.match(scene).candidate is not None
    assert matcher.match(scene).candidate is not None
    assert calls == 2  # positive and empty negative sets, each prepared once


def test_oversized_profile_uses_compiled_plan_and_bounded_fine_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, mask = _target()
    calls = 0
    original = visual_target_matcher._variant_match

    def counting_variant_match(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(visual_target_matcher, "_variant_match", counting_variant_match)
    matcher = VisualTargetMatcher(_oversized_rotating_profile())

    result = matcher.match(_scene((target, mask, 18, 28)))

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert matcher._compiled_plan.source_work.raw_pose_variants == 351
    assert matcher._compiled_plan.shape.detailed_comparisons <= 32
    assert calls <= 8  # one candidate, globally capped pose shortlist


def test_coarse_ranking_sends_at_most_four_candidates_to_fine_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, mask = _target()
    calls = 0
    original = visual_target_matcher._verify_candidate
    boxes = [(x, 20, 28, 32) for x in range(0, 72, 6)]

    def counting_verify(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(
        visual_target_matcher,
        "_generate_candidates",
        lambda *_args, **_kwargs: boxes,
    )
    monkeypatch.setattr(visual_target_matcher, "_verify_candidate", counting_verify)

    match_visual_target(_scene((target, mask, 18, 28)), _profile())

    assert calls == 4


def test_larger_approved_appearance_is_not_rejected_by_candidate_area_gate() -> None:
    examples: list[VisualTargetExample] = []
    for size in (30, 30, 30, 30, 37):
        crop_size = size + 8
        image = np.full((crop_size, crop_size, 3), 35, dtype=np.uint8)
        mask = np.zeros((crop_size, crop_size), dtype=np.uint8)
        cv2.rectangle(image, (4, 4), (size + 3, size + 3), (230, 180, 90), -1)
        cv2.line(image, (6, 6), (size + 1, size + 1), (255, 255, 255), 2)
        cv2.rectangle(mask, (4, 4), (size + 3, size + 3), 255, -1)
        examples.append(
            VisualTargetExample(
                example_id=str(uuid4()),
                png_bytes=_png(image),
                mask_png_bytes=_png(mask),
                source_width=160,
                source_height=120,
                target_box=(0.1, 0.1, 0.1 + size / 160, 0.1 + size / 120),
            )
        )
    profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Varied appearances",
        tracking_policy={"mode": "immediate"},
        positive_examples=examples,
    )
    large = cv2.imdecode(
        np.frombuffer(examples[-1].png_bytes, dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    large_mask = cv2.imdecode(
        np.frombuffer(examples[-1].mask_png_bytes, dtype=np.uint8),
        cv2.IMREAD_GRAYSCALE,
    )
    scene = np.full((120, 160, 3), 35, dtype=np.uint8)
    _paste(scene, large, large_mask, 70, 40)

    result = match_visual_target(_png(scene), profile)

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None


def test_fragmented_small_target_uses_direct_template_proposals() -> None:
    image = np.zeros((36, 36, 3), dtype=np.uint8)
    mask = np.zeros((36, 36), dtype=np.uint8)
    for x, y in ((18, 5), (18, 18), (18, 31), (5, 18), (31, 18)):
        cv2.circle(image, (x, y), 2, (235, 245, 255), thickness=-1)
        cv2.circle(mask, (x, y), 2, 255, thickness=-1)
    example = VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(image),
        mask_png_bytes=_png(mask),
        source_width=120,
        source_height=100,
        target_box=(0.1, 0.1, 0.4, 0.46),
    )
    profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Fragmented sprite",
        tracking_policy={"mode": "immediate"},
        positive_examples=[example],
    )
    scene = np.full((100, 120, 3), 20, dtype=np.uint8)
    _paste(scene, image, mask, 48, 32)

    result = match_visual_target(_png(scene), profile)

    assert result.state is VisualTargetMatchState.ACCEPTED
    assert result.candidate is not None
    assert result.candidate.x == pytest.approx(48, abs=4)
    assert result.candidate.y == pytest.approx(32, abs=4)


def test_direct_proposal_examples_are_bounded_and_rotate_across_frames() -> None:
    examples: list[VisualTargetExample] = []
    for index in range(5):
        image = np.zeros((24, 24, 3), dtype=np.uint8)
        mask = np.zeros((24, 24), dtype=np.uint8)
        center = (4 + index * 4, 12)
        cv2.circle(image, center, 4, (80 + index * 30, 220, 245), -1)
        cv2.circle(mask, center, 4, 255, -1)
        examples.append(
            VisualTargetExample(
                example_id=str(uuid4()),
                png_bytes=_png(image),
                mask_png_bytes=_png(mask),
                source_width=100,
                source_height=80,
                target_box=(0.0, 0.0, 0.24, 0.3),
            )
        )
    profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Animated target",
        variation_policy={"rotation": "any_angle", "size": "same"},
        positive_examples=examples,
    )
    matcher = VisualTargetMatcher(profile)

    first = matcher._next_direct_proposal_examples()
    second = matcher._next_direct_proposal_examples()
    third = matcher._next_direct_proposal_examples()

    assert len(first) == len(second) == len(third) == 2
    assert [item.example_id for item in first] == [
        matcher._compiled_plan.positive_examples[0].example_id,
        matcher._compiled_plan.positive_examples[1].example_id,
    ]
    assert [item.example_id for item in second] == [
        matcher._compiled_plan.positive_examples[2].example_id,
        matcher._compiled_plan.positive_examples[3].example_id,
    ]
    assert [item.example_id for item in third] == [
        matcher._compiled_plan.positive_examples[4].example_id,
        matcher._compiled_plan.positive_examples[0].example_id,
    ]


def test_expired_direct_proposal_budget_keeps_contour_candidates() -> None:
    profile = _profile()
    target, mask = _target()
    scene = np.full((80, 100, 3), 25, dtype=np.uint8)
    _paste(scene, target, mask, 18, 28)

    boxes = visual_target_matcher._generate_candidates(
        scene,
        profile,
        profile.positive_examples,
        is_cancelled=None,
        deadline=0.0,
        max_candidates=24,
        max_candidate_pixels=262_144,
    )

    assert boxes
