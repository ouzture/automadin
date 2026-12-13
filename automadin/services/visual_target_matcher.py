"""Bounded, ambiguity-safe matching for visual target profiles.

This module is intentionally independent from legacy visual-rule commands.  It
does not click, retain screenshots, or select a numerically best candidate when
identity is too close to a competing result.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from time import monotonic
from typing import Iterable

import numpy as np

from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.opencv_loader import load_cv2
from automadin.services.visual_target_compiler import (
    CompiledPoseVariant,
    CompiledVisualTargetPlan,
    compile_visual_target_plan,
)
from automadin.services.visual_target_plan import VisualTargetPlanLimits


cv2 = load_cv2()

DEFAULT_MAX_CANDIDATES = 24
DEFAULT_MAX_VARIANTS = 48
DEFAULT_MAX_EXAMPLES = 64
DEFAULT_MAX_FINE_CANDIDATES = 4
DEFAULT_MAX_FINE_VARIANTS = 8
DEFAULT_MAX_VERIFICATION_SECONDS = 1.0
DEFAULT_MAX_DIRECT_PROPOSAL_EXAMPLES = 2
DEFAULT_MAX_DIRECT_SEARCH_PIXELS = 200_000
DEFAULT_DIRECT_PROPOSAL_SECONDS = 0.30
DEFAULT_MAX_FRAME_PIXELS = 12_000_000
DEFAULT_MAX_CANDIDATE_PIXELS = 262_144
DEFAULT_ABSOLUTE_IDENTITY_FLOOR = 0.72
DEFAULT_AMBIGUITY_SEPARATION = 0.08
DEFAULT_NEGATIVE_REJECTION_MARGIN = 0.02


class VisualTargetMatchError(RuntimeError):
    """Base error for bounded visual-target matching failures."""


class VisualTargetMatchCancelledError(VisualTargetMatchError):
    """The caller cancelled matching before an identity decision was made."""


class VisualTargetMatchBudgetError(VisualTargetMatchError):
    """The image or requested variation work exceeds the matcher budget."""


class VisualTargetMatchState(str, Enum):
    ACCEPTED = "accepted"
    PENDING_CONFIRMATION = "pending_confirmation"
    AMBIGUOUS = "ambiguous"
    ABSENT = "absent"
    INCONCLUSIVE_BUDGET = "inconclusive_budget"


@dataclass(frozen=True, slots=True)
class VisualTargetCandidate:
    """One verified region in absolute surface coordinates."""

    x: int
    y: int
    width: int
    height: int
    identity_score: float
    negative_score: float
    pose_id: str
    rotation_degrees: float


@dataclass(frozen=True, slots=True)
class VisualTargetMatchResult:
    """A non-clicking identity decision, including safe ambiguity evidence."""

    state: VisualTargetMatchState
    candidate: VisualTargetCandidate | None
    runner_up: VisualTargetCandidate | None
    candidates_considered: int
    verified_candidates: int
    rejected_candidates: tuple[VisualTargetCandidate, ...] = ()


@dataclass(frozen=True, slots=True)
class _PoseVariant:
    example_id: str
    bgr: np.ndarray
    mask: np.ndarray
    angle: float
    signature: np.ndarray


class VisualTargetMatcher:
    """Operation-scoped lazy cache for safe derived profile variants."""

    def __init__(
        self,
        profile: VisualTargetProfile,
        *,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        max_variants: int = DEFAULT_MAX_VARIANTS,
        max_examples: int = DEFAULT_MAX_EXAMPLES,
        max_verification_seconds: float = DEFAULT_MAX_VERIFICATION_SECONDS,
        max_frame_pixels: int = DEFAULT_MAX_FRAME_PIXELS,
        max_candidate_pixels: int = DEFAULT_MAX_CANDIDATE_PIXELS,
        absolute_identity_floor: float = DEFAULT_ABSOLUTE_IDENTITY_FLOOR,
        ambiguity_separation: float = DEFAULT_AMBIGUITY_SEPARATION,
        negative_rejection_margin: float = DEFAULT_NEGATIVE_REJECTION_MARGIN,
    ) -> None:
        self.profile = profile
        self.max_candidates = max_candidates
        self.max_variants = max_variants
        self.max_examples = max_examples
        self.max_verification_seconds = max_verification_seconds
        self.max_frame_pixels = max_frame_pixels
        self.max_candidate_pixels = max_candidate_pixels
        self.absolute_identity_floor = absolute_identity_floor
        self.ambiguity_separation = ambiguity_separation
        self.negative_rejection_margin = negative_rejection_margin
        self._positive_variants: tuple[_PoseVariant, ...] | None = None
        self._negative_variants: tuple[_PoseVariant, ...] | None = None
        self._direct_example_offset = 0
        self._compiled_plan = compile_visual_target_plan(
            profile,
            limits=_plan_limits(
                max_candidates=max_candidates,
                max_variants=max_variants,
            ),
        )

    def match(
        self,
        frame_png_bytes: bytes,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> VisualTargetMatchResult:
        return match_visual_target(
            frame_png_bytes,
            self.profile,
            is_cancelled=is_cancelled,
            max_candidates=self.max_candidates,
            max_variants=self.max_variants,
            max_examples=self.max_examples,
            max_verification_seconds=self.max_verification_seconds,
            max_frame_pixels=self.max_frame_pixels,
            max_candidate_pixels=self.max_candidate_pixels,
            absolute_identity_floor=self.absolute_identity_floor,
            ambiguity_separation=self.ambiguity_separation,
            negative_rejection_margin=self.negative_rejection_margin,
            _variant_cache=self,
            _compiled_plan=self._compiled_plan,
        )

    def _next_direct_proposal_examples(self) -> tuple[VisualTargetExample, ...]:
        """Rotate a small broad-search sample across successive frames."""
        examples = self._compiled_plan.positive_examples
        if not examples:
            return ()
        count = min(DEFAULT_MAX_DIRECT_PROPOSAL_EXAMPLES, len(examples))
        selected = tuple(
            examples[(self._direct_example_offset + index) % len(examples)]
            for index in range(count)
        )
        self._direct_example_offset = (self._direct_example_offset + count) % len(examples)
        return selected


def match_visual_target(
    frame_png_bytes: bytes,
    profile: VisualTargetProfile,
    *,
    is_cancelled: Callable[[], bool] | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    max_variants: int = DEFAULT_MAX_VARIANTS,
    max_examples: int = DEFAULT_MAX_EXAMPLES,
    max_verification_seconds: float = DEFAULT_MAX_VERIFICATION_SECONDS,
    max_frame_pixels: int = DEFAULT_MAX_FRAME_PIXELS,
    max_candidate_pixels: int = DEFAULT_MAX_CANDIDATE_PIXELS,
    absolute_identity_floor: float = DEFAULT_ABSOLUTE_IDENTITY_FLOOR,
    ambiguity_separation: float = DEFAULT_AMBIGUITY_SEPARATION,
    negative_rejection_margin: float = DEFAULT_NEGATIVE_REJECTION_MARGIN,
    _variant_cache: VisualTargetMatcher | None = None,
    _compiled_plan: CompiledVisualTargetPlan | None = None,
) -> VisualTargetMatchResult:
    """Match one fresh frame with bounded work and explicit ambiguity handling."""
    _check_cancelled(is_cancelled)
    if (
        max_candidates <= 0
        or max_variants <= 0
        or max_frame_pixels <= 0
        or max_candidate_pixels <= 0
        or max_examples <= 0
        or max_verification_seconds <= 0
    ):
        raise ValueError("matcher limits must be positive")
    if not 0 <= absolute_identity_floor <= 1:
        raise ValueError("absolute_identity_floor must be between 0 and 1")
    if not 0 <= ambiguity_separation <= 1:
        raise ValueError("ambiguity_separation must be between 0 and 1")
    if not 0 <= negative_rejection_margin <= 1:
        raise ValueError("negative_rejection_margin must be between 0 and 1")
    if not profile.positive_examples:
        raise VisualTargetMatchError("Visual target profile has no positive examples.")

    if max_variants != DEFAULT_MAX_VARIANTS:
        variants_per_example = (
            len(_rotation_angles(profile.variation_policy["rotation"]))
            * len(_scale_factors(profile.variation_policy["size"]))
        )
        if variants_per_example > max_variants:
            raise VisualTargetMatchBudgetError(
                "A target example requires too many pose variants to match safely."
            )

    plan = _compiled_plan or compile_visual_target_plan(
        profile,
        limits=_plan_limits(
            max_candidates=max_candidates,
            max_variants=max_variants,
        ),
    )

    frame = _decode_color(frame_png_bytes)
    height, width = frame.shape[:2]
    if width * height > max_frame_pixels:
        raise VisualTargetMatchBudgetError("The captured frame is too large to match safely.")
    examples = (*plan.positive_examples, *plan.negative_examples)
    if len(examples) > max_examples:
        raise VisualTargetMatchBudgetError(
            "The target profile has too many examples to match safely."
        )
    verification_deadline = monotonic() + max_verification_seconds
    variants = (
        _variant_cache._positive_variants
        if _variant_cache is not None
        else None
    )
    negatives = (
        _variant_cache._negative_variants
        if _variant_cache is not None
        else None
    )
    if variants is None:
        variants = _compiled_pose_variants(
            plan.positive_examples,
            plan.pose_variants,
            kind="positive",
            is_cancelled=is_cancelled,
            deadline=verification_deadline,
        )
        if _variant_cache is not None:
            _variant_cache._positive_variants = variants
    if negatives is None:
        negatives = _compiled_pose_variants(
            plan.negative_examples,
            plan.pose_variants,
            kind="negative",
            is_cancelled=is_cancelled,
            deadline=verification_deadline,
        )
        if _variant_cache is not None:
            _variant_cache._negative_variants = negatives
    _check_cancelled(is_cancelled)

    proposal_examples = (
        _variant_cache._next_direct_proposal_examples()
        if _variant_cache is not None
        else plan.positive_examples[:DEFAULT_MAX_DIRECT_PROPOSAL_EXAMPLES]
    )
    boxes = _generate_candidates(
        frame,
        profile,
        proposal_examples,
        is_cancelled=is_cancelled,
        deadline=verification_deadline,
        max_candidates=max_candidates,
        max_candidate_pixels=max_candidate_pixels,
    )
    boxes = _rank_candidate_boxes(
        frame,
        boxes,
        plan.positive_examples,
        maximum=plan.shape.fine_candidates,
        is_cancelled=is_cancelled,
        deadline=verification_deadline,
    )
    _check_verification_budget(verification_deadline)
    verified: list[VisualTargetCandidate] = []
    rejected: list[VisualTargetCandidate] = []
    for box in boxes:
        _check_cancelled(is_cancelled)
        region = frame[box[1]:box[1] + box[3], box[0]:box[0] + box[2]]
        candidate_positives, candidate_negatives = _shortlist_pose_variants(
            region,
            variants,
            negatives,
            maximum=plan.shape.variants_per_fine_candidate,
        )
        candidate, rejected_by_negative = _verify_candidate(
            frame,
            box,
            candidate_positives,
            candidate_negatives,
            is_cancelled,
            negative_rejection_margin=negative_rejection_margin,
            verification_deadline=verification_deadline,
        )
        if candidate is not None:
            (rejected if rejected_by_negative else verified).append(candidate)
    _check_verification_budget(verification_deadline)

    verified.sort(
        key=lambda item: (
            -item.identity_score,
            item.negative_score,
            item.y,
            item.x,
            item.pose_id,
        )
    )
    unique_verified: list[VisualTargetCandidate] = []
    for item in verified:
        item_box = (item.x, item.y, item.width, item.height)
        if any(
            _same_candidate_region(
                item_box,
                (existing.x, existing.y, existing.width, existing.height),
            )
            for existing in unique_verified
        ):
            continue
        unique_verified.append(item)
    passing = [
        item
        for item in unique_verified
        if item.identity_score >= absolute_identity_floor
    ]
    if not passing:
        return VisualTargetMatchResult(
            VisualTargetMatchState.ABSENT,
            None,
            None,
            len(boxes),
            len(unique_verified),
            tuple(rejected),
        )

    winner = passing[0]
    runner_up = passing[1] if len(passing) > 1 else None
    if runner_up is not None and winner.identity_score - runner_up.identity_score < ambiguity_separation:
        return VisualTargetMatchResult(
            VisualTargetMatchState.AMBIGUOUS,
            winner,
            runner_up,
            len(boxes),
            len(unique_verified),
            tuple(rejected),
        )
    state = (
        VisualTargetMatchState.PENDING_CONFIRMATION
        if profile.tracking_policy["mode"] == "confirm"
        else VisualTargetMatchState.ACCEPTED
    )
    return VisualTargetMatchResult(
        state,
        winner,
        runner_up,
        len(boxes),
        len(unique_verified),
        tuple(rejected),
    )


def _generate_candidates(
    frame: np.ndarray,
    profile: VisualTargetProfile,
    examples: Iterable[VisualTargetExample],
    *,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
    max_candidates: int,
    max_candidate_pixels: int,
) -> list[tuple[int, int, int, int]]:
    height, width = frame.shape[:2]
    left, top, right, bottom = _search_bounds(profile, width, height)
    search = frame[top:bottom, left:right]
    gray = cv2.cvtColor(search, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), dtype=np.uint8), iterations=1)
    contours, _hierarchy = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    minimum_area, maximum_area = _candidate_area_bounds(profile, width, height)
    maximum_area = min(maximum_area, max_candidate_pixels)
    boxes: list[tuple[int, int, int, int]] = []
    for contour in contours:
        x, y, candidate_width, candidate_height = cv2.boundingRect(contour)
        area = candidate_width * candidate_height
        if area < minimum_area or area > maximum_area:
            continue
        padding = _candidate_padding(profile, candidate_width, candidate_height)
        padded_x = max(0, x - padding)
        padded_y = max(0, y - padding)
        padded_right = min(search.shape[1], x + candidate_width + padding)
        padded_bottom = min(search.shape[0], y + candidate_height + padding)
        boxes.append(
            (
                left + padded_x,
                top + padded_y,
                padded_right - padded_x,
                padded_bottom - padded_y,
            )
        )
    direct_deadline = min(
        deadline,
        monotonic() + DEFAULT_DIRECT_PROPOSAL_SECONDS,
    )
    boxes.extend(
        _direct_template_candidates(
            frame,
            profile,
            examples,
            is_cancelled=is_cancelled,
            deadline=direct_deadline,
            maximum=max_candidates,
        )
    )
    boxes.sort(key=lambda box: (-(box[2] * box[3]), box[1], box[0]))
    deduplicated: list[tuple[int, int, int, int]] = []
    for box in boxes:
        if all(not _same_candidate_region(box, existing) for existing in deduplicated):
            deduplicated.append(box)
        if len(deduplicated) >= max_candidates:
            break
    return deduplicated


def _same_candidate_region(
    left: tuple[int, int, int, int],
    right: tuple[int, int, int, int],
) -> bool:
    if _iou(left, right) >= 0.25:
        return True
    left_center = (left[0] + left[2] / 2.0, left[1] + left[3] / 2.0)
    right_center = (right[0] + right[2] / 2.0, right[1] + right[3] / 2.0)
    separation = float(np.hypot(
        left_center[0] - right_center[0],
        left_center[1] - right_center[1],
    ))
    local_scale = min(max(left[2], left[3]), max(right[2], right[3]))
    return separation <= local_scale


def _direct_template_candidates(
    frame: np.ndarray,
    profile: VisualTargetProfile,
    examples: Iterable[VisualTargetExample],
    *,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
    maximum: int,
) -> list[tuple[int, int, int, int]]:
    """Propose tiny or fragmented targets without requiring one large contour."""
    if maximum <= 0:
        return []
    frame_height, frame_width = frame.shape[:2]
    left, top, right, bottom = _search_bounds(profile, frame_width, frame_height)
    search = frame[top:bottom, left:right]
    search_pixels = search.shape[0] * search.shape[1]
    coarse_scale = min(
        1.0,
        max(0.25, float(np.sqrt(DEFAULT_MAX_DIRECT_SEARCH_PIXELS / search_pixels))),
    )
    coarse_search = (
        cv2.resize(search, None, fx=coarse_scale, fy=coarse_scale, interpolation=cv2.INTER_AREA)
        if coarse_scale < 1.0
        else search
    )
    proposals: list[tuple[float, tuple[int, int, int, int]]] = []
    for example in examples:
        _check_cancelled(is_cancelled)
        if monotonic() >= deadline:
            break
        image, mask = _example_pixels(example)
        height, width = image.shape[:2]
        if max(width, height) > 96 or width > search.shape[1] or height > search.shape[0]:
            continue
        coarse_image = image
        coarse_mask = mask
        if coarse_scale < 1.0:
            coarse_width = max(4, round(width * coarse_scale))
            coarse_height = max(4, round(height * coarse_scale))
            coarse_image = cv2.resize(
                image,
                (coarse_width, coarse_height),
                interpolation=cv2.INTER_AREA,
            )
            coarse_mask = cv2.resize(
                mask,
                (coarse_width, coarse_height),
                interpolation=cv2.INTER_NEAREST,
            )
        response = cv2.matchTemplate(
            coarse_search,
            coarse_image,
            cv2.TM_SQDIFF_NORMED,
            mask=coarse_mask,
        )
        response = np.nan_to_num(response, nan=2.0, posinf=2.0, neginf=2.0)
        for _index in range(min(2, maximum)):
            difference, _maximum, point, _maximum_point = cv2.minMaxLoc(response)
            score = 1.0 - float(difference)
            if score < 0.70:
                break
            point_x = round(point[0] / coarse_scale)
            point_y = round(point[1] / coarse_scale)
            padding = _candidate_padding(profile, width, height)
            x = max(0, point_x - padding)
            y = max(0, point_y - padding)
            proposal_right = min(search.shape[1], point_x + width + padding)
            proposal_bottom = min(search.shape[0], point_y + height + padding)
            proposals.append(
                (
                    float(score),
                    (
                        left + x,
                        top + y,
                        proposal_right - x,
                        proposal_bottom - y,
                    ),
                )
            )
            suppress_left = max(0, point[0] - coarse_image.shape[1] // 2)
            suppress_top = max(0, point[1] - coarse_image.shape[0] // 2)
            suppress_right = min(
                response.shape[1],
                point[0] + coarse_image.shape[1] // 2 + 1,
            )
            suppress_bottom = min(
                response.shape[0],
                point[1] + coarse_image.shape[0] // 2 + 1,
            )
            response[
                suppress_top:suppress_bottom,
                suppress_left:suppress_right,
            ] = 2.0
        if monotonic() >= deadline:
            break
    proposals.sort(key=lambda item: (-item[0], item[1][1], item[1][0]))
    return [box for _score, box in proposals[:maximum]]


def _candidate_padding(
    profile: VisualTargetProfile,
    width: int,
    height: int,
) -> int:
    rotation = profile.variation_policy["rotation"]
    factor = {"none": 0.08, "some": 0.45, "any_angle": 0.72}.get(rotation)
    if factor is None:
        raise VisualTargetMatchError("Visual target profile has an invalid rotation policy.")
    return max(1, round(max(width, height) * factor))


def _verify_candidate(
    frame: np.ndarray,
    box: tuple[int, int, int, int],
    positives: Iterable[_PoseVariant],
    negatives: Iterable[_PoseVariant],
    is_cancelled: Callable[[], bool] | None,
    *,
    negative_rejection_margin: float,
    verification_deadline: float,
) -> tuple[VisualTargetCandidate | None, bool]:
    x, y, width, height = box
    region = frame[y:y + height, x:x + width]
    best: tuple[float, _PoseVariant, int, int, int, int] | None = None
    for variant in positives:
        _check_cancelled(is_cancelled)
        if monotonic() >= verification_deadline:
            raise VisualTargetMatchBudgetError(
                "Visual target verification exceeded its per-frame time budget."
            )
        score, offset_x, offset_y, matched_width, matched_height = _variant_match(region, variant)
        if best is None or score > best[0]:
            best = score, variant, offset_x, offset_y, matched_width, matched_height
    if best is None:
        return None, False
    negative_score = 0.0
    for variant in negatives:
        _check_cancelled(is_cancelled)
        if monotonic() >= verification_deadline:
            raise VisualTargetMatchBudgetError(
                "Visual target verification exceeded its per-frame time budget."
            )
        negative_score = max(negative_score, _variant_match(region, variant)[0])
    candidate = VisualTargetCandidate(
        x=x + best[2],
        y=y + best[3],
        width=best[4],
        height=best[5],
        identity_score=best[0],
        negative_score=negative_score,
        pose_id=best[1].example_id,
        rotation_degrees=best[1].angle,
    )
    return candidate, negative_score >= best[0] - negative_rejection_margin


def _pose_variants(
    examples: Iterable[VisualTargetExample],
    rotation_policy: str,
    size_policy: str,
    *,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
) -> tuple[_PoseVariant, ...]:
    variants: list[_PoseVariant] = []
    for example in examples:
        _check_variant_preparation_budget(is_cancelled, deadline)
        image, mask = _example_pixels(example)
        for angle in _rotation_angles(rotation_policy):
            _check_variant_preparation_budget(is_cancelled, deadline)
            bgr, rotated_mask = _rotate_masked(image, mask, angle)
            for scale in _scale_factors(size_policy):
                _check_variant_preparation_budget(is_cancelled, deadline)
                scaled_bgr, scaled_mask = _scale_masked(bgr, rotated_mask, scale)
                variants.append(
                    _PoseVariant(
                        example.example_id,
                        scaled_bgr,
                        scaled_mask,
                        angle,
                        _appearance_signature(scaled_bgr, scaled_mask),
                    )
                )
    return tuple(variants)


def _plan_limits(*, max_candidates: int, max_variants: int) -> VisualTargetPlanLimits:
    """Apply caller reductions without allowing expansion beyond product limits."""
    broad = min(DEFAULT_MAX_CANDIDATES, max_candidates)
    poses = min(DEFAULT_MAX_VARIANTS, max_variants)
    return VisualTargetPlanLimits(
        max_pose_variants=poses,
        max_broad_candidates=broad,
        max_fine_candidates=min(DEFAULT_MAX_FINE_CANDIDATES, broad),
        max_variants_per_fine_candidate=min(DEFAULT_MAX_FINE_VARIANTS, poses),
    )


def _compiled_pose_variants(
    examples: Iterable[VisualTargetExample],
    specifications: Iterable[CompiledPoseVariant],
    *,
    kind: str,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
) -> tuple[_PoseVariant, ...]:
    """Materialize only the globally allocated poses for one evidence kind."""
    by_id = {example.example_id: example for example in examples}
    decoded: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    variants: list[_PoseVariant] = []
    for specification in specifications:
        if specification.kind != kind:
            continue
        _check_variant_preparation_budget(is_cancelled, deadline)
        example = by_id.get(specification.example_id)
        if example is None:
            raise VisualTargetMatchError(
                "A compiled visual-target pose no longer has approved evidence."
            )
        source = decoded.get(example.example_id)
        if source is None:
            source = _example_pixels(example)
            decoded[example.example_id] = source
        rotated_bgr, rotated_mask = _rotate_masked(
            source[0],
            source[1],
            specification.rotation_degrees,
        )
        bgr, mask = _scale_masked(
            rotated_bgr,
            rotated_mask,
            specification.scale,
        )
        variants.append(
            _PoseVariant(
                example_id=example.example_id,
                bgr=bgr,
                mask=mask,
                angle=specification.rotation_degrees,
                signature=_appearance_signature(bgr, mask),
            )
        )
    return tuple(variants)


def _rank_candidate_boxes(
    frame: np.ndarray,
    boxes: Iterable[tuple[int, int, int, int]],
    examples: Iterable[VisualTargetExample],
    *,
    maximum: int,
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
) -> list[tuple[int, int, int, int]]:
    """Use inexpensive appearance evidence before masked pose verification."""
    example_signatures = [
        _appearance_signature(*_example_pixels(example))
        for example in examples
    ]
    ranked: list[tuple[float, tuple[int, int, int, int]]] = []
    for box in boxes:
        _check_cancelled(is_cancelled)
        _check_verification_budget(deadline)
        x, y, width, height = box
        region = frame[y:y + height, x:x + width]
        signature = _appearance_signature(region)
        score = max(
            (_signature_similarity(signature, expected) for expected in example_signatures),
            default=0.0,
        )
        ranked.append((score, box))
    ranked.sort(
        key=lambda item: (
            -item[0],
            -(item[1][2] * item[1][3]),
            item[1][1],
            item[1][0],
        )
    )
    return [box for _score, box in ranked[:maximum]]


def _shortlist_pose_variants(
    region: np.ndarray,
    positives: Iterable[_PoseVariant],
    negatives: Iterable[_PoseVariant],
    *,
    maximum: int,
) -> tuple[tuple[_PoseVariant, ...], tuple[_PoseVariant, ...]]:
    """Reserve a small negative budget and cap all detailed comparisons."""
    positive_items = tuple(positives)
    negative_items = tuple(negatives)
    if not positive_items or maximum <= 0:
        return (), ()
    region_signature = _appearance_signature(region)
    negative_limit = min(len(negative_items), 2, max(0, maximum - 1))
    positive_limit = max(1, maximum - negative_limit)

    def ranked(
        variants: tuple[_PoseVariant, ...],
        limit: int,
    ) -> tuple[_PoseVariant, ...]:
        ordered = sorted(
            variants,
            key=lambda variant: (
                -_signature_similarity(region_signature, variant.signature),
                abs(variant.angle),
                variant.example_id,
            ),
        )
        return tuple(ordered[:limit])

    return ranked(positive_items, positive_limit), ranked(negative_items, negative_limit)


def _appearance_signature(image: np.ndarray, mask: np.ndarray | None = None) -> np.ndarray:
    """Return a small color, edge, and aspect signature for cheap ranking."""
    if image.size == 0:
        return np.zeros(26, dtype=np.float32)
    if mask is not None and mask.shape != image.shape[:2]:
        raise VisualTargetMatchError("A profile example mask does not match its crop.")
    selected = mask > 0 if mask is not None else np.ones(image.shape[:2], dtype=bool)
    if not np.any(selected):
        return np.zeros(26, dtype=np.float32)
    values: list[float] = []
    for channel in range(3):
        histogram, _edges = np.histogram(
            image[:, :, channel][selected],
            bins=8,
            range=(0, 256),
        )
        normalized = histogram.astype(np.float32)
        normalized /= max(1.0, float(np.sum(normalized)))
        values.extend(float(item) for item in normalized)
    grayscale = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(grayscale, 40, 120)
    edge_density = float(np.mean(edges[selected] > 0))
    aspect = float(image.shape[1] / max(1, image.shape[0]))
    values.extend((edge_density, min(4.0, aspect) / 4.0))
    return np.asarray(values, dtype=np.float32)


def _signature_similarity(left: np.ndarray, right: np.ndarray) -> float:
    histogram = float(np.sum(np.minimum(left[:24], right[:24])) / 3.0)
    edge = 1.0 - min(1.0, abs(float(left[24] - right[24])))
    aspect = 1.0 - min(1.0, abs(float(left[25] - right[25])))
    return histogram * 0.75 + edge * 0.15 + aspect * 0.10


def _check_variant_preparation_budget(
    is_cancelled: Callable[[], bool] | None,
    deadline: float,
) -> None:
    _check_cancelled(is_cancelled)
    _check_verification_budget(
        deadline,
        message="Visual target preparation exceeded its per-frame time budget.",
    )


def _check_verification_budget(
    deadline: float,
    *,
    message: str = "Visual target verification exceeded its per-frame time budget.",
) -> None:
    if monotonic() >= deadline:
        raise VisualTargetMatchBudgetError(message)


def _rotation_angles(policy: str) -> tuple[float, ...]:
    if policy == "none":
        return (0.0,)
    if policy == "some":
        return (-45.0, -22.5, 0.0, 22.5, 45.0)
    if policy == "any_angle":
        return tuple(float(value) for value in range(-180, 181, 30))
    raise VisualTargetMatchError("Visual target profile has an invalid rotation policy.")


def _scale_factors(policy: str) -> tuple[float, ...]:
    if policy == "same":
        return (1.0,)
    if policy == "may_change":
        return (0.7, 1.0, 1.35)
    raise VisualTargetMatchError("Visual target profile has an invalid size policy.")


def _rotate_masked(image: np.ndarray, mask: np.ndarray, angle: float) -> tuple[np.ndarray, np.ndarray]:
    if angle == 0:
        return image, mask
    height, width = image.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), angle, 1.0)
    cosine, sine = abs(matrix[0, 0]), abs(matrix[0, 1])
    rotated_width = max(2, int(round(height * sine + width * cosine)))
    rotated_height = max(2, int(round(height * cosine + width * sine)))
    matrix[0, 2] += rotated_width / 2.0 - width / 2.0
    matrix[1, 2] += rotated_height / 2.0 - height / 2.0
    return (
        cv2.warpAffine(image, matrix, (rotated_width, rotated_height), borderValue=(0, 0, 0)),
        cv2.warpAffine(mask, matrix, (rotated_width, rotated_height), borderValue=0),
    )


def _scale_masked(image: np.ndarray, mask: np.ndarray, scale: float) -> tuple[np.ndarray, np.ndarray]:
    if scale == 1.0:
        return image, mask
    width = max(2, int(round(image.shape[1] * scale)))
    height = max(2, int(round(image.shape[0] * scale)))
    return (
        cv2.resize(image, (width, height), interpolation=cv2.INTER_LINEAR),
        cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST),
    )


def _masked_similarity(region: np.ndarray, variant: _PoseVariant) -> float:
    resized = cv2.resize(region, (variant.bgr.shape[1], variant.bgr.shape[0]), interpolation=cv2.INTER_AREA)
    foreground = variant.mask > 0
    if not np.any(foreground):
        return 0.0
    difference = np.abs(resized.astype(np.float32) - variant.bgr.astype(np.float32))
    color_similarity = 1.0 - float(np.mean(difference[foreground]) / 255.0)
    edges_region = cv2.Canny(cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY), 40, 120)
    edges_pose = cv2.Canny(cv2.cvtColor(variant.bgr, cv2.COLOR_BGR2GRAY), 40, 120)
    edge_similarity = 1.0 - float(np.mean(np.abs(edges_region.astype(np.float32) - edges_pose.astype(np.float32))[foreground]) / 255.0)
    return max(0.0, min(1.0, color_similarity * 0.7 + edge_similarity * 0.3))


def _variant_match(
    region: np.ndarray,
    variant: _PoseVariant,
) -> tuple[float, int, int, int, int]:
    """Verify one pose only inside a preselected candidate region."""
    variant_height, variant_width = variant.bgr.shape[:2]
    region_height, region_width = region.shape[:2]
    if variant_height <= region_height and variant_width <= region_width:
        response = cv2.matchTemplate(
            region,
            variant.bgr,
            cv2.TM_CCORR_NORMED,
            mask=variant.mask,
        )
        _minimum, score, _minimum_point, point = cv2.minMaxLoc(response)
        correlation = float(score) if np.isfinite(score) else 0.0
        matched = region[
            int(point[1]):int(point[1]) + variant_height,
            int(point[0]):int(point[0]) + variant_width,
        ]
        absolute = _masked_similarity(matched, variant)
        combined = correlation * 0.55 + absolute * 0.45
        return combined, int(point[0]), int(point[1]), variant_width, variant_height
    return _masked_similarity(region, variant), 0, 0, region_width, region_height


def _search_bounds(profile: VisualTargetProfile, width: int, height: int) -> tuple[int, int, int, int]:
    if profile.search_policy["mode"] == "full_surface":
        return 0, 0, width, height
    region = profile.search_policy["region"]
    if not isinstance(region, tuple) or len(region) != 4:
        raise VisualTargetMatchError("Visual target profile has an invalid search region.")
    left, top, right, bottom = region
    return (
        int(round(float(left) * width)),
        int(round(float(top) * height)),
        int(round(float(right) * width)),
        int(round(float(bottom) * height)),
    )


def _candidate_area_bounds(profile: VisualTargetProfile, width: int, height: int) -> tuple[int, int]:
    source_areas = [
        (example.target_box[2] - example.target_box[0])
        * (example.target_box[3] - example.target_box[1])
        * example.source_width
        * example.source_height
        for example in profile.positive_examples
    ]
    minimum_source = max(4.0, float(min(source_areas)))
    maximum_source = max(4.0, float(max(source_areas)))
    if profile.variation_policy["size"] == "may_change":
        return max(4, int(minimum_source * 0.10)), max(16, int(maximum_source * 8.0))
    return max(4, int(minimum_source * 0.25)), max(16, int(maximum_source * 3.0))


def _example_pixels(example: VisualTargetExample) -> tuple[np.ndarray, np.ndarray]:
    image = _decode_color(example.png_bytes)
    mask = _effective_example_mask(
        example,
        image,
        _decode_mask(example.mask_png_bytes),
    )
    return image, mask


def _effective_example_mask(
    example: VisualTargetExample,
    image: np.ndarray,
    mask: np.ndarray,
) -> np.ndarray:
    """Exclude stored context padding, including in existing profiles."""
    if image.shape[:2] != mask.shape:
        raise VisualTargetMatchError("A profile example mask does not match its crop.")
    crop_height, crop_width = mask.shape
    target_width = max(
        1,
        round(
            (example.target_box[2] - example.target_box[0])
            * example.source_width
        ),
    )
    target_height = max(
        1,
        round(
            (example.target_box[3] - example.target_box[1])
            * example.source_height
        ),
    )
    target_width = min(crop_width, target_width)
    target_height = min(crop_height, target_height)
    left = max(0, (crop_width - target_width) // 2)
    top = max(0, (crop_height - target_height) // 2)
    clipped = np.zeros_like(mask)
    clipped[top:top + target_height, left:left + target_width] = mask[
        top:top + target_height,
        left:left + target_width,
    ]
    return clipped


def _decode_color(png_bytes: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise VisualTargetMatchError("Visual target input is not a supported image.")
    return image


def _decode_mask(png_bytes: bytes) -> np.ndarray:
    mask = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if mask is None or mask.size == 0:
        raise VisualTargetMatchError("Visual target mask is not a supported image.")
    return mask


def _iou(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> float:
    left_x, left_y, left_width, left_height = left
    right_x, right_y, right_width, right_height = right
    overlap_left = max(left_x, right_x)
    overlap_top = max(left_y, right_y)
    overlap_right = min(left_x + left_width, right_x + right_width)
    overlap_bottom = min(left_y + left_height, right_y + right_height)
    overlap = max(0, overlap_right - overlap_left) * max(0, overlap_bottom - overlap_top)
    union = left_width * left_height + right_width * right_height - overlap
    return overlap / union if union else 0.0


def _check_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if is_cancelled is not None and is_cancelled():
        raise VisualTargetMatchCancelledError("Visual target matching was cancelled.")
