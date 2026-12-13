from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.visual_target_compiler import (
    VisualTargetCompileError,
    compile_visual_target_plan,
    examples_outside_search_region,
)


def _png(image: np.ndarray) -> bytes:
    encoded, payload = cv2.imencode(".png", image)
    assert encoded
    return bytes(payload)


def _example(index: int, *, pinned: bool = True) -> VisualTargetExample:
    image = np.zeros((24, 24, 4), dtype=np.uint8)
    mask = np.zeros((24, 24), dtype=np.uint8)
    radius = 4 + index % 6
    cv2.circle(mask, (12, 12), radius, 255, thickness=-1)
    image[:, :, :3] = (40 + index % 5 * 20, 120, 220)
    image[:, :, 3] = mask
    return VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=_png(image),
        mask_png_bytes=_png(mask),
        source_width=100,
        source_height=80,
        target_box=(0.1, 0.2, 0.4, 0.6),
        pinned=pinned,
    )


def _profile(*, positives: int = 27, negatives: int = 8) -> VisualTargetProfile:
    return VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Compiler target",
        variation_policy={"rotation": "any_angle", "size": "may_change"},
        positive_examples=[_example(index) for index in range(positives)],
        negative_examples=[_example(index + 100) for index in range(negatives)],
    )


def test_compiler_curates_oversized_approved_evidence_without_mutating_it() -> None:
    profile = _profile()

    plan = compile_visual_target_plan(profile)

    assert len(profile.positive_examples) == 27
    assert len(profile.negative_examples) == 8
    assert 1 <= len(plan.positive_examples) <= 6
    assert len(plan.negative_examples) <= 4
    assert len(plan.pose_variants) <= 48
    assert plan.shape.detailed_comparisons <= 32
    assert plan.source_work.requires_curation


def test_user_pinning_cannot_bypass_compiled_plan_limits() -> None:
    profile = _profile(positives=27, negatives=0)
    assert all(example.pinned for example in profile.positive_examples)

    plan = compile_visual_target_plan(profile)

    assert len(plan.positive_examples) <= 6
    assert len(plan.pose_variants) <= 48


def test_compilation_is_deterministic_for_the_same_profile_revision() -> None:
    profile = _profile()

    first = compile_visual_target_plan(profile)
    second = compile_visual_target_plan(profile)

    assert first.revision_hash == second.revision_hash
    assert [item.example_id for item in first.positive_examples] == [
        item.example_id for item in second.positive_examples
    ]
    assert first.pose_variants == second.pose_variants


def test_revision_hash_changes_with_approved_evidence() -> None:
    profile = _profile(positives=2, negatives=0)
    first = compile_visual_target_plan(profile)
    changed = replace(
        profile.positive_examples[0],
        png_bytes=profile.positive_examples[0].png_bytes + b"changed",
    )
    profile.positive_examples[0] = changed

    second = compile_visual_target_plan(profile)

    assert second.revision_hash != first.revision_hash


def test_compiler_requires_positive_evidence() -> None:
    profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Empty",
    )

    with pytest.raises(VisualTargetCompileError, match="Teach at least one"):
        compile_visual_target_plan(profile)


def test_rotation_budget_is_balanced_and_covers_every_requested_angle() -> None:
    profile = _profile(positives=5, negatives=0)

    plan = compile_visual_target_plan(profile)
    angles_by_example = {
        example.example_id: {
            variant.rotation_degrees
            for variant in plan.pose_variants
            if variant.example_id == example.example_id
        }
        for example in plan.positive_examples
    }

    assert all(0.0 in angles for angles in angles_by_example.values())
    assert max(map(len, angles_by_example.values())) - min(
        map(len, angles_by_example.values())
    ) <= 1
    assert set().union(*angles_by_example.values()) == {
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
    }


def test_search_region_audit_finds_learned_evidence_it_mostly_excludes() -> None:
    inside = _example(1)
    outside = replace(
        _example(2),
        target_box=(0.75, 0.2, 0.95, 0.6),
    )
    profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Search audit",
        search_policy={"mode": "fixed_region", "region": (0.0, 0.0, 0.8, 1.0)},
        positive_examples=[inside, outside],
    )

    assert examples_outside_search_region(profile) == (outside.example_id,)

    profile.search_policy = {"mode": "full_surface", "region": None}
    assert examples_outside_search_region(profile) == ()
