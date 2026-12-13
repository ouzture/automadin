"""Pure workload accounting for bounded visual-target recognition plans.

Approved examples are evidence, not an instruction to multiply every crop by
every pose during runtime.  This module makes the raw workload visible to the
future profile compiler and defines limits for the compiled plan as a whole.
It deliberately has no OpenCV or Qt dependency.
"""

from __future__ import annotations

from dataclasses import dataclass

from automadin.models.visual_target_profile import VisualTargetProfile


_ROTATION_VARIANT_COUNTS = {
    "none": 1,
    "some": 5,
    "any_angle": 13,
}
_SCALE_VARIANT_COUNTS = {
    "same": 1,
    "may_change": 3,
}


class VisualTargetPlanBudgetError(ValueError):
    """A compiled recognition plan exceeds a global workload limit."""


@dataclass(frozen=True, slots=True)
class VisualTargetPlanLimits:
    """Hard limits for one complete compiled recognition plan."""

    max_positive_examples: int = 6
    max_negative_examples: int = 4
    max_pose_variants: int = 48
    max_broad_candidates: int = 24
    max_fine_candidates: int = 4
    max_variants_per_fine_candidate: int = 8

    def __post_init__(self) -> None:
        if any(
            value <= 0
            for value in (
                self.max_positive_examples,
                self.max_negative_examples,
                self.max_pose_variants,
                self.max_broad_candidates,
                self.max_fine_candidates,
                self.max_variants_per_fine_candidate,
            )
        ):
            raise ValueError("visual-target plan limits must be positive")
        if self.max_fine_candidates > self.max_broad_candidates:
            raise ValueError("fine candidate limit cannot exceed broad candidate limit")

    @property
    def max_detailed_comparisons(self) -> int:
        return self.max_fine_candidates * self.max_variants_per_fine_candidate


DEFAULT_VISUAL_TARGET_PLAN_LIMITS = VisualTargetPlanLimits()


@dataclass(frozen=True, slots=True)
class VisualTargetPlanShape:
    """Count-only shape emitted by a profile compiler."""

    positive_examples: int
    negative_examples: int
    pose_variants: int
    broad_candidates: int
    fine_candidates: int
    variants_per_fine_candidate: int

    def __post_init__(self) -> None:
        if any(
            value < 0
            for value in (
                self.positive_examples,
                self.negative_examples,
                self.pose_variants,
                self.broad_candidates,
                self.fine_candidates,
                self.variants_per_fine_candidate,
            )
        ):
            raise ValueError("visual-target plan counts cannot be negative")

    @property
    def detailed_comparisons(self) -> int:
        return self.fine_candidates * self.variants_per_fine_candidate


@dataclass(frozen=True, slots=True)
class VisualTargetWorkEstimate:
    """Raw legacy workload implied by all approved profile evidence."""

    approved_positive_examples: int
    approved_negative_examples: int
    variants_per_example: int
    raw_pose_variants: int
    legacy_candidate_limit: int
    legacy_worst_case_comparisons: int
    requires_curation: bool


def estimate_visual_target_work(
    profile: VisualTargetProfile,
    *,
    legacy_candidate_limit: int = 32,
    limits: VisualTargetPlanLimits = DEFAULT_VISUAL_TARGET_PLAN_LIMITS,
) -> VisualTargetWorkEstimate:
    """Estimate the multiplicative work of the pre-compiler matcher.

    This is diagnostic accounting only.  The future compiler chooses the
    actual bounded examples and variants rather than truncating by list order.
    """
    if legacy_candidate_limit <= 0:
        raise ValueError("legacy candidate limit must be positive")
    rotation = profile.variation_policy["rotation"]
    size = profile.variation_policy["size"]
    try:
        variants_per_example = (
            _ROTATION_VARIANT_COUNTS[rotation] * _SCALE_VARIANT_COUNTS[size]
        )
    except KeyError as exc:  # Defensive for profiles loaded outside model validation.
        raise ValueError("visual-target profile has an unsupported variation policy") from exc
    positives = len(profile.positive_examples)
    negatives = len(profile.negative_examples)
    raw_pose_variants = (positives + negatives) * variants_per_example
    legacy_comparisons = raw_pose_variants * legacy_candidate_limit
    requires_curation = (
        positives > limits.max_positive_examples
        or negatives > limits.max_negative_examples
        or raw_pose_variants > limits.max_pose_variants
        or legacy_comparisons > limits.max_detailed_comparisons
    )
    return VisualTargetWorkEstimate(
        approved_positive_examples=positives,
        approved_negative_examples=negatives,
        variants_per_example=variants_per_example,
        raw_pose_variants=raw_pose_variants,
        legacy_candidate_limit=legacy_candidate_limit,
        legacy_worst_case_comparisons=legacy_comparisons,
        requires_curation=requires_curation,
    )


def validate_visual_target_plan_shape(
    shape: VisualTargetPlanShape,
    *,
    limits: VisualTargetPlanLimits = DEFAULT_VISUAL_TARGET_PLAN_LIMITS,
) -> VisualTargetPlanShape:
    """Reject a compiler output that exceeds any complete-plan limit."""
    checks = (
        (shape.positive_examples, limits.max_positive_examples, "positive examples"),
        (shape.negative_examples, limits.max_negative_examples, "negative examples"),
        (shape.pose_variants, limits.max_pose_variants, "pose variants"),
        (shape.broad_candidates, limits.max_broad_candidates, "broad candidates"),
        (shape.fine_candidates, limits.max_fine_candidates, "fine candidates"),
        (
            shape.variants_per_fine_candidate,
            limits.max_variants_per_fine_candidate,
            "fine variants per candidate",
        ),
        (
            shape.detailed_comparisons,
            limits.max_detailed_comparisons,
            "detailed comparisons",
        ),
    )
    for actual, maximum, label in checks:
        if actual > maximum:
            raise VisualTargetPlanBudgetError(
                f"Visual-target plan exceeds the global {label} limit "
                f"({actual} > {maximum})."
            )
    if shape.fine_candidates > shape.broad_candidates:
        raise VisualTargetPlanBudgetError(
            "Visual-target plan cannot fine-check more candidates than it proposed."
        )
    if shape.pose_variants == 0 and (shape.positive_examples or shape.negative_examples):
        raise VisualTargetPlanBudgetError(
            "Visual-target plan with active examples must contain pose variants."
        )
    return shape
