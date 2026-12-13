"""Compile approved visual-target evidence into a globally bounded plan."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Literal

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.visual_target_examples import select_representative_poses
from automadin.services.visual_target_plan import (
    DEFAULT_VISUAL_TARGET_PLAN_LIMITS,
    VisualTargetPlanLimits,
    VisualTargetPlanShape,
    VisualTargetWorkEstimate,
    estimate_visual_target_work,
    validate_visual_target_plan_shape,
)


class VisualTargetCompileError(ValueError):
    """Approved evidence cannot produce a safe recognition plan."""


def examples_outside_search_region(
    profile: VisualTargetProfile,
    *,
    minimum_overlap: float = 0.8,
) -> tuple[str, ...]:
    """Return evidence mostly excluded by the profile's fixed search area."""
    if not 0.0 <= minimum_overlap <= 1.0:
        raise ValueError("minimum_overlap must be between zero and one")
    if profile.search_policy["mode"] == "full_surface":
        return ()
    region = profile.search_policy["region"]
    if not isinstance(region, tuple) or len(region) != 4:
        raise VisualTargetCompileError("The target search area is invalid.")
    region_left, region_top, region_right, region_bottom = region
    excluded: list[str] = []
    for example in profile.positive_examples:
        left, top, right, bottom = example.target_box
        area = (right - left) * (bottom - top)
        overlap = max(0.0, min(right, region_right) - max(left, region_left)) * max(
            0.0,
            min(bottom, region_bottom) - max(top, region_top),
        )
        if not area or overlap / area < minimum_overlap:
            excluded.append(example.example_id)
    return tuple(excluded)


@dataclass(frozen=True, slots=True)
class CompiledPoseVariant:
    """One bounded pose requested from an active canonical example."""

    example_id: str
    kind: Literal["positive", "negative"]
    rotation_degrees: float
    scale: float


@dataclass(frozen=True, slots=True)
class CompiledVisualTargetPlan:
    """Deterministic, count-bounded input for the coarse-to-fine matcher."""

    profile_id: str
    revision_hash: str
    positive_examples: tuple[VisualTargetExample, ...]
    negative_examples: tuple[VisualTargetExample, ...]
    pose_variants: tuple[CompiledPoseVariant, ...]
    shape: VisualTargetPlanShape
    source_work: VisualTargetWorkEstimate


def compile_visual_target_plan(
    profile: VisualTargetProfile,
    *,
    limits: VisualTargetPlanLimits = DEFAULT_VISUAL_TARGET_PLAN_LIMITS,
) -> CompiledVisualTargetPlan:
    """Select representative evidence and allocate one global pose budget."""
    if not profile.positive_examples:
        raise VisualTargetCompileError(
            "Teach at least one target appearance before checking this target."
        )
    positives = tuple(
        select_representative_poses(
            profile.positive_examples,
            max_unpinned=limits.max_positive_examples,
            preserve_pinned=False,
        ).retained
    )
    negatives = tuple(
        select_representative_poses(
            profile.negative_examples,
            max_unpinned=limits.max_negative_examples,
            preserve_pinned=False,
        ).retained
    )
    if not positives:
        raise VisualTargetCompileError(
            "The approved target appearances could not produce a recognition plan."
        )
    variants = _allocate_pose_variants(
        positives,
        negatives,
        rotation_policy=profile.variation_policy["rotation"],
        size_policy=profile.variation_policy["size"],
        maximum=limits.max_pose_variants,
    )
    shape = VisualTargetPlanShape(
        positive_examples=len(positives),
        negative_examples=len(negatives),
        pose_variants=len(variants),
        broad_candidates=limits.max_broad_candidates,
        fine_candidates=limits.max_fine_candidates,
        variants_per_fine_candidate=min(
            limits.max_variants_per_fine_candidate,
            len(variants),
        ),
    )
    validate_visual_target_plan_shape(shape, limits=limits)
    return CompiledVisualTargetPlan(
        profile_id=profile.profile_id,
        revision_hash=_profile_revision_hash(profile),
        positive_examples=positives,
        negative_examples=negatives,
        pose_variants=variants,
        shape=shape,
        source_work=estimate_visual_target_work(profile, limits=limits),
    )


def _allocate_pose_variants(
    positives: tuple[VisualTargetExample, ...],
    negatives: tuple[VisualTargetExample, ...],
    *,
    rotation_policy: str,
    size_policy: str,
    maximum: int,
) -> tuple[CompiledPoseVariant, ...]:
    examples = (
        *((example, "positive") for example in positives),
        *((example, "negative") for example in negatives),
    )
    options = _pose_options(rotation_policy, size_policy)
    variants: list[CompiledPoseVariant] = []
    if not examples or not options:
        return ()

    # Every retained appearance first gets its unchanged pose. Distribute the
    # remaining options with different deterministic offsets so a global cap
    # cannot remove the same end of the rotation range from every appearance.
    base_angle, base_scale = options[0]
    for example, kind in examples:
        if len(variants) >= maximum:
            return tuple(variants)
        variants.append(
            CompiledPoseVariant(
                example_id=example.example_id,
                kind=kind,
                rotation_degrees=base_angle,
                scale=base_scale,
            )
        )

    remaining = options[1:]
    if not remaining:
        return tuple(variants)
    option_orders: list[tuple[tuple[float, float], ...]] = []
    for index in range(len(examples)):
        offset = index * len(remaining) // len(examples)
        option_orders.append(remaining[offset:] + remaining[:offset])
    for option_index in range(len(remaining)):
        for example_index, (example, kind) in enumerate(examples):
            if len(variants) >= maximum:
                return tuple(variants)
            angle, scale = option_orders[example_index][option_index]
            variants.append(
                CompiledPoseVariant(
                    example_id=example.example_id,
                    kind=kind,
                    rotation_degrees=angle,
                    scale=scale,
                )
            )
    return tuple(variants)


def _pose_options(rotation_policy: str, size_policy: str) -> tuple[tuple[float, float], ...]:
    rotations = {
        "none": (0.0,),
        "some": (0.0, -22.5, 22.5, -45.0, 45.0),
        "any_angle": (
            0.0,
            -30.0,
            30.0,
            -60.0,
            60.0,
            -90.0,
            90.0,
            -120.0,
            120.0,
            -150.0,
            150.0,
            180.0,
        ),
    }
    scales = {
        "same": (1.0,),
        "may_change": (1.0, 0.7, 1.35),
    }
    try:
        angles = rotations[rotation_policy]
        factors = scales[size_policy]
    except KeyError as exc:
        raise VisualTargetCompileError(
            "The target has an unsupported rotation or size setting."
        ) from exc
    return tuple(
        (angle, scale)
        for scale in factors
        for angle in angles
    )


def _profile_revision_hash(profile: VisualTargetProfile) -> str:
    digest = sha256()
    digest.update(str(profile.format_version).encode("ascii"))
    digest.update(
        json.dumps(
            {
                "variation": profile.variation_policy,
                "search": profile.search_policy,
                "tracking": profile.tracking_policy,
                "click": profile.click_policy,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    for kind, examples in (
        (b"positive", profile.positive_examples),
        (b"negative", profile.negative_examples),
    ):
        digest.update(kind)
        for example in examples:
            digest.update(example.example_id.encode("ascii"))
            digest.update(sha256(example.png_bytes).digest())
            digest.update(sha256(example.mask_png_bytes).digest())
    return digest.hexdigest()
