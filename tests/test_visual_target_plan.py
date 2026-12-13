from __future__ import annotations

from uuid import uuid4

import pytest

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.visual_target_plan import (
    DEFAULT_VISUAL_TARGET_PLAN_LIMITS,
    VisualTargetPlanBudgetError,
    VisualTargetPlanShape,
    estimate_visual_target_work,
    validate_visual_target_plan_shape,
)


def _example() -> VisualTargetExample:
    return VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=b"synthetic-png",
        mask_png_bytes=b"synthetic-mask",
        source_width=100,
        source_height=80,
        target_box=(0.1, 0.2, 0.3, 0.5),
    )


def _profile(*, positives: int, negatives: int = 0) -> VisualTargetProfile:
    return VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Rotating target",
        variation_policy={"rotation": "any_angle", "size": "same"},
        positive_examples=[_example() for _index in range(positives)],
        negative_examples=[_example() for _index in range(negatives)],
    )


def test_legacy_work_estimate_reproduces_oversized_rotating_profile() -> None:
    estimate = estimate_visual_target_work(_profile(positives=27))

    assert estimate.variants_per_example == 13
    assert estimate.raw_pose_variants == 351
    assert estimate.legacy_candidate_limit == 32
    assert estimate.legacy_worst_case_comparisons == 11_232
    assert estimate.requires_curation


def test_global_limits_cap_detailed_work_at_32_comparisons() -> None:
    limits = DEFAULT_VISUAL_TARGET_PLAN_LIMITS
    shape = VisualTargetPlanShape(
        positive_examples=limits.max_positive_examples,
        negative_examples=limits.max_negative_examples,
        pose_variants=limits.max_pose_variants,
        broad_candidates=limits.max_broad_candidates,
        fine_candidates=limits.max_fine_candidates,
        variants_per_fine_candidate=limits.max_variants_per_fine_candidate,
    )

    assert validate_visual_target_plan_shape(shape) is shape
    assert shape.detailed_comparisons == 32
    assert shape.detailed_comparisons == limits.max_detailed_comparisons


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("positive_examples", 7, "positive examples"),
        ("negative_examples", 5, "negative examples"),
        ("pose_variants", 49, "pose variants"),
        ("broad_candidates", 25, "broad candidates"),
        ("fine_candidates", 5, "fine candidates"),
        ("variants_per_fine_candidate", 9, "fine variants"),
    ],
)
def test_compiler_output_cannot_exceed_a_global_limit(
    field: str,
    value: int,
    message: str,
) -> None:
    values = {
        "positive_examples": 6,
        "negative_examples": 4,
        "pose_variants": 48,
        "broad_candidates": 24,
        "fine_candidates": 4,
        "variants_per_fine_candidate": 8,
    }
    values[field] = value

    with pytest.raises(VisualTargetPlanBudgetError, match=message):
        validate_visual_target_plan_shape(VisualTargetPlanShape(**values))


def test_approved_evidence_does_not_count_as_a_valid_compiled_plan() -> None:
    estimate = estimate_visual_target_work(_profile(positives=27))
    uncurated_shape = VisualTargetPlanShape(
        positive_examples=estimate.approved_positive_examples,
        negative_examples=estimate.approved_negative_examples,
        pose_variants=estimate.raw_pose_variants,
        broad_candidates=estimate.legacy_candidate_limit,
        fine_candidates=estimate.legacy_candidate_limit,
        variants_per_fine_candidate=estimate.raw_pose_variants,
    )

    with pytest.raises(VisualTargetPlanBudgetError):
        validate_visual_target_plan_shape(uncurated_shape)


def test_plan_limits_reject_invalid_relationships() -> None:
    with pytest.raises(VisualTargetPlanBudgetError, match="more candidates"):
        validate_visual_target_plan_shape(
            VisualTargetPlanShape(
                positive_examples=1,
                negative_examples=0,
                pose_variants=1,
                broad_candidates=2,
                fine_candidates=3,
                variants_per_fine_candidate=1,
            )
        )
