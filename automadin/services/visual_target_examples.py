"""Qt-free preparation of approved visual-target examples.

The service works only with in-memory capture bursts.  It does not persist a
teaching frame, path, or recording: callers receive cropped example and mask
bytes suitable for explicit profile approval.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence
from uuid import uuid4

import numpy as np

from automadin.models.visual_target_profile import VisualTargetExample
from automadin.services.capture_burst import CaptureBurst
from automadin.services.opencv_loader import load_cv2


cv2 = load_cv2()


DEFAULT_CONTEXT_PADDING_FRACTION = 0.12
DEFAULT_MAX_TRACKING_FRAMES = 60
DEFAULT_MAX_TRACKING_PIXELS = 48_000_000
DEFAULT_MAX_UNPINNED_POSES = 24
MIN_MASK_COVERAGE = 0.005
MAX_MASK_COVERAGE = 0.95
_DESCRIPTOR_SIZE = 16


class VisualTargetExampleError(ValueError):
    """An in-memory annotation cannot safely become an approved example."""


@dataclass(frozen=True, slots=True)
class PixelBox:
    """A half-open whole-pixel rectangle in a captured source frame."""

    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, int) and not isinstance(value, bool)
            for value in (self.left, self.top, self.right, self.bottom)
        ):
            raise VisualTargetExampleError("Annotation bounds must use whole pixels.")
        if self.left >= self.right or self.top >= self.bottom:
            raise VisualTargetExampleError("Annotation bounds must have positive area.")

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def clamped(self, width: int, height: int) -> PixelBox:
        return PixelBox(
            left=max(0, min(width, self.left)),
            top=max(0, min(height, self.top)),
            right=max(0, min(width, self.right)),
            bottom=max(0, min(height, self.bottom)),
        )


@dataclass(frozen=True, slots=True)
class BurstAnnotation:
    """An editable proposal for one burst frame; it is never persisted itself."""

    frame_index: int
    target_box: PixelBox
    provenance: str
    confidence: float | None = None
    accepted: bool = False
    pinned: bool = False

    def with_box(self, target_box: PixelBox) -> BurstAnnotation:
        """Return an explicitly user-corrected proposal."""
        return replace(self, target_box=target_box, provenance="manual")

    def accept(self, *, pinned: bool | None = None) -> BurstAnnotation:
        return replace(self, accepted=True, pinned=self.pinned if pinned is None else pinned)


@dataclass(frozen=True, slots=True)
class PreparedVisualTargetExample:
    """Approved crop evidence plus a safe foreground click-point suggestion."""

    example: VisualTargetExample
    suggested_safe_point: tuple[float, float]
    mask_coverage: float


@dataclass(frozen=True, slots=True)
class PoseSelection:
    """Deterministic representative-pose selection without persisted descriptors."""

    retained: tuple[VisualTargetExample, ...]
    discarded_example_ids: tuple[str, ...]


def validate_example_safe_point(
    example: VisualTargetExample,
    point: tuple[float, float],
) -> tuple[float, float]:
    """Validate one normalized click point against an approved example mask."""
    normalized = _normalized_point(point)
    mask = _decode_mask(example.mask_png_bytes)
    image = _decode_frame(example.png_bytes)
    _validate_mask(mask, image.shape[:2])
    _validate_click_point(mask, normalized, allow_outside_mask=False)
    return normalized


def suggest_shared_safe_point(
    examples: Sequence[VisualTargetExample],
    *,
    grid_size: int = 101,
) -> tuple[float, float] | None:
    """Return the safest normalized foreground point shared by every example.

    Masks can have different pixel dimensions, so they are sampled on a bounded
    normalized grid.  The winning point maximizes the minimum foreground
    clearance across all appearances rather than favouring one pose.
    """
    if grid_size < 3:
        raise ValueError("shared safe-point grid size must be at least 3")
    if not examples:
        return None

    valid = np.ones((grid_size, grid_size), dtype=bool)
    minimum_clearance = np.full(
        (grid_size, grid_size),
        np.inf,
        dtype=np.float32,
    )
    normalized_axis = np.linspace(0.0, 1.0, grid_size)
    for example in examples:
        mask = _decode_mask(example.mask_png_bytes)
        image = _decode_frame(example.png_bytes)
        _validate_mask(mask, image.shape[:2])
        height, width = mask.shape
        xs = np.rint(normalized_axis * max(0, width - 1)).astype(np.intp)
        ys = np.rint(normalized_axis * max(0, height - 1)).astype(np.intp)
        sampled_mask = mask[np.ix_(ys, xs)] > 0
        valid &= sampled_mask
        distance = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
        sampled_distance = distance[np.ix_(ys, xs)] / max(width, height, 1)
        minimum_clearance = np.minimum(minimum_clearance, sampled_distance)

    if not np.any(valid):
        return None
    scores = np.where(valid, minimum_clearance, -1.0)
    y, x = np.unravel_index(int(np.argmax(scores)), scores.shape)
    return x / (grid_size - 1), y / (grid_size - 1)


def correct_example_mask(
    example: VisualTargetExample,
    point: tuple[float, float],
    *,
    foreground: bool,
    brush_radius_fraction: float = 0.08,
) -> VisualTargetExample:
    """Apply one bounded foreground/background brush mark to an approved crop."""
    normalized = _normalized_point(point)
    if not 0.01 <= brush_radius_fraction <= 0.25:
        raise ValueError("Mask correction brush size is invalid.")
    image = cv2.imdecode(
        np.frombuffer(example.png_bytes, dtype=np.uint8),
        cv2.IMREAD_UNCHANGED,
    )
    mask = _decode_mask(example.mask_png_bytes)
    if image is None or image.size == 0 or image.shape[:2] != mask.shape:
        raise VisualTargetExampleError(
            "The approved example and foreground mask do not match."
        )
    height, width = mask.shape
    x = round(normalized[0] * max(0, width - 1))
    y = round(normalized[1] * max(0, height - 1))
    radius = max(1, round(max(width, height) * brush_radius_fraction))
    corrected = mask.copy()
    cv2.circle(corrected, (x, y), radius, 255 if foreground else 0, thickness=-1)
    _validate_mask(corrected, image.shape[:2])
    canonical = image
    if canonical.ndim != 3:
        raise VisualTargetExampleError("The approved target crop is invalid.")
    if canonical.shape[2] == 3:
        canonical = cv2.cvtColor(canonical, cv2.COLOR_BGR2BGRA)
    elif canonical.shape[2] != 4:
        raise VisualTargetExampleError("The approved target crop is invalid.")
    canonical = canonical.copy()
    canonical[:, :, 3] = corrected
    return replace(
        example,
        png_bytes=_encode_png(canonical),
        mask_png_bytes=_encode_png(corrected),
    )


def propose_tracked_annotations(
    burst: CaptureBurst,
    seed: BurstAnnotation,
    *,
    max_frames: int = DEFAULT_MAX_TRACKING_FRAMES,
    max_pixels: int = DEFAULT_MAX_TRACKING_PIXELS,
) -> tuple[BurstAnnotation, ...]:
    """Create editable, bounded initial proposals from a manually drawn seed.

    This is deliberately a teaching-time association aid, not the production
    runtime matcher.  It scans only the finite burst and returns pending
    proposals so users can correct or remove every automatic result.
    """
    if max_frames <= 0 or max_pixels <= 0:
        raise ValueError("tracking limits must be positive")
    if len(burst.frames) > max_frames:
        raise VisualTargetExampleError("The example burst has too many frames to annotate.")
    if not 0 <= seed.frame_index < len(burst.frames):
        raise VisualTargetExampleError("The seed annotation frame is unavailable.")

    decoded = [_decode_frame(frame.png_bytes) for frame in burst.frames]
    if sum(image.shape[0] * image.shape[1] for image in decoded) > max_pixels:
        raise VisualTargetExampleError("The example burst is too large to annotate safely.")
    seed_image = decoded[seed.frame_index]
    seed_box = seed.target_box.clamped(seed_image.shape[1], seed_image.shape[0])
    template = seed_image[seed_box.top:seed_box.bottom, seed_box.left:seed_box.right]
    if template.size == 0:
        raise VisualTargetExampleError("The seed annotation is outside its captured frame.")

    proposals: list[BurstAnnotation] = []
    for index, image in enumerate(decoded):
        if index == seed.frame_index:
            proposals.append(replace(seed, provenance="manual"))
            continue
        if image.shape[0] < template.shape[0] or image.shape[1] < template.shape[1]:
            continue
        response = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
        _minimum, confidence, _minimum_point, point = cv2.minMaxLoc(response)
        left, top = point
        proposals.append(
            BurstAnnotation(
                frame_index=index,
                target_box=PixelBox(
                    left=left,
                    top=top,
                    right=left + template.shape[1],
                    bottom=top + template.shape[0],
                ),
                provenance="tracked",
                confidence=float(confidence),
            )
        )
    return tuple(proposals)


def prepare_approved_example(
    burst: CaptureBurst,
    annotation: BurstAnnotation,
    *,
    context_padding_fraction: float = DEFAULT_CONTEXT_PADDING_FRACTION,
    corrected_mask_png_bytes: bytes | None = None,
    safe_click_point: tuple[float, float] | None = None,
    allow_outside_mask: bool = False,
) -> PreparedVisualTargetExample:
    """Crop one accepted annotation, derive a mask, and validate its click point."""
    if not annotation.accepted:
        raise VisualTargetExampleError("Only accepted annotations can become examples.")
    if not 0 <= context_padding_fraction <= 0.25:
        raise ValueError("context_padding_fraction must be between 0 and 0.25")
    if not 0 <= annotation.frame_index < len(burst.frames):
        raise VisualTargetExampleError("The annotation frame is unavailable.")

    frame = burst.frames[annotation.frame_index]
    image = _decode_frame(frame.png_bytes)
    height, width = image.shape[:2]
    target_box = annotation.target_box.clamped(width, height)
    padded_box = _padded_box(target_box, width, height, context_padding_fraction)
    crop = image[padded_box.top:padded_box.bottom, padded_box.left:padded_box.right]
    mask = (
        _decode_mask(corrected_mask_png_bytes)
        if corrected_mask_png_bytes is not None
        else _propose_foreground_mask(crop)
    )
    mask = _clip_mask_to_target(mask, target_box, padded_box)
    coverage = _validate_mask(mask, crop.shape[:2])
    suggestion = _safe_point_for_mask(mask)
    click_point = suggestion if safe_click_point is None else _normalized_point(safe_click_point)
    _validate_click_point(mask, click_point, allow_outside_mask=allow_outside_mask)
    canonical_crop = cv2.cvtColor(crop, cv2.COLOR_BGR2BGRA)
    canonical_crop[:, :, 3] = mask
    png_bytes = _encode_png(canonical_crop)
    mask_png_bytes = _encode_png(mask)
    observed_at_offset_ms = round(
        (frame.captured_at_monotonic - burst.started_at_monotonic) * 1000
    )
    example = VisualTargetExample(
        example_id=str(uuid4()),
        png_bytes=png_bytes,
        mask_png_bytes=mask_png_bytes,
        source_width=width,
        source_height=height,
        target_box=(
            target_box.left / width,
            target_box.top / height,
            target_box.right / width,
            target_box.bottom / height,
        ),
        observed_at_offset_ms=max(0, observed_at_offset_ms),
        pinned=annotation.pinned,
        provenance=annotation.provenance,
    )
    return PreparedVisualTargetExample(example, click_point, coverage)


def select_representative_poses(
    examples: Sequence[VisualTargetExample],
    *,
    max_unpinned: int = DEFAULT_MAX_UNPINNED_POSES,
    duplicate_distance: float = 0.04,
    preserve_pinned: bool = True,
) -> PoseSelection:
    """Keep all pinned examples and deterministically retain diverse poses."""
    if max_unpinned < 0:
        raise ValueError("max_unpinned cannot be negative")
    if not 0 <= duplicate_distance <= 1:
        raise ValueError("duplicate_distance must be between 0 and 1")
    if len({example.example_id for example in examples}) != len(examples):
        raise VisualTargetExampleError("Example IDs must be unique for pose selection.")

    pinned = [example for example in examples if example.pinned] if preserve_pinned else []
    unpinned = sorted(
        (
            example
            for example in examples
            if not preserve_pinned or not example.pinned
        ),
        key=lambda example: example.example_id,
    )
    descriptors = {example.example_id: _descriptor(example) for example in unpinned}
    clusters: list[list[VisualTargetExample]] = []
    for example in unpinned:
        descriptor = descriptors[example.example_id]
        for cluster in clusters:
            representative = cluster[0]
            if _descriptor_distance(descriptor, descriptors[representative.example_id]) <= duplicate_distance:
                cluster.append(example)
                break
        else:
            clusters.append([example])

    candidates = [cluster[0] for cluster in clusters]
    selected: list[VisualTargetExample] = []
    while candidates and len(selected) < max_unpinned:
        if not selected:
            chosen = candidates[0]
        else:
            chosen = max(
                candidates,
                key=lambda candidate: (
                    min(
                        _descriptor_distance(
                            descriptors[candidate.example_id],
                            descriptors[existing.example_id],
                        )
                        for existing in selected
                    ),
                    candidate.example_id,
                ),
            )
        selected.append(chosen)
        candidates.remove(chosen)

    retained_ids = {example.example_id for example in (*pinned, *selected)}
    return PoseSelection(
        retained=tuple(example for example in examples if example.example_id in retained_ids),
        discarded_example_ids=tuple(
            example.example_id for example in examples if example.example_id not in retained_ids
        ),
    )


def _decode_frame(png_bytes: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise VisualTargetExampleError("The captured frame is not a supported image.")
    return image


def _decode_mask(png_bytes: bytes) -> np.ndarray:
    mask = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if mask is None or mask.size == 0:
        raise VisualTargetExampleError("The corrected foreground mask is not a supported image.")
    return np.where(mask > 0, 255, 0).astype(np.uint8)


def _padded_box(box: PixelBox, width: int, height: int, padding: float) -> PixelBox:
    pad_x = round(box.width * padding)
    pad_y = round(box.height * padding)
    return PixelBox(
        max(0, box.left - pad_x),
        max(0, box.top - pad_y),
        min(width, box.right + pad_x),
        min(height, box.bottom + pad_y),
    )


def _propose_foreground_mask(crop: np.ndarray) -> np.ndarray:
    if crop.shape[0] < 2 or crop.shape[1] < 2:
        raise VisualTargetExampleError("The selected target is too small to mask.")
    border = np.concatenate((crop[0], crop[-1], crop[:, 0], crop[:, -1])).astype(np.float32)
    background = np.median(border, axis=0)
    distance = np.linalg.norm(crop.astype(np.float32) - background, axis=2)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 40, 120)
    mask = np.where((distance >= 24) | (edges > 0), 255, 0).astype(np.uint8)
    kernel = np.ones((3, 3), dtype=np.uint8)
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)


def _clip_mask_to_target(
    mask: np.ndarray,
    target_box: PixelBox,
    padded_box: PixelBox,
) -> np.ndarray:
    """Keep context pixels available for display but never call them foreground."""
    clipped = np.zeros_like(mask)
    left = target_box.left - padded_box.left
    top = target_box.top - padded_box.top
    right = left + target_box.width
    bottom = top + target_box.height
    clipped[top:bottom, left:right] = mask[top:bottom, left:right]
    return clipped


def _validate_mask(mask: np.ndarray, expected_shape: tuple[int, int]) -> float:
    if mask.shape != expected_shape:
        raise VisualTargetExampleError("The foreground mask does not match the crop size.")
    coverage = float(cv2.countNonZero(mask)) / float(mask.size)
    if coverage < MIN_MASK_COVERAGE:
        raise VisualTargetExampleError("The proposed foreground mask is empty.")
    if coverage > MAX_MASK_COVERAGE:
        raise VisualTargetExampleError("The proposed foreground mask covers nearly the full crop.")
    return coverage


def _safe_point_for_mask(mask: np.ndarray) -> tuple[float, float]:
    distance = cv2.distanceTransform(mask, cv2.DIST_L2, 3)
    _minimum, _maximum, _minimum_point, point = cv2.minMaxLoc(distance)
    x, y = point
    height, width = mask.shape
    return x / max(1, width - 1), y / max(1, height - 1)


def _normalized_point(value: tuple[float, float]) -> tuple[float, float]:
    if len(value) != 2:
        raise VisualTargetExampleError("Safe click point must contain two coordinates.")
    x, y = (float(item) for item in value)
    if not 0 <= x <= 1 or not 0 <= y <= 1:
        raise VisualTargetExampleError("Safe click point must be inside the target crop.")
    return x, y


def _validate_click_point(
    mask: np.ndarray,
    point: tuple[float, float],
    *,
    allow_outside_mask: bool,
) -> None:
    height, width = mask.shape
    x = round(point[0] * max(0, width - 1))
    y = round(point[1] * max(0, height - 1))
    if mask[y, x] == 0 and not allow_outside_mask:
        raise VisualTargetExampleError("Safe click point must be on the accepted foreground.")


def _encode_png(image: np.ndarray) -> bytes:
    encoded, payload = cv2.imencode(".png", image)
    if not encoded:
        raise VisualTargetExampleError("The approved target crop could not be encoded.")
    return bytes(payload)


def _descriptor(example: VisualTargetExample) -> np.ndarray:
    image = _decode_frame(example.png_bytes)
    mask = cv2.imdecode(np.frombuffer(example.mask_png_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if mask is None:
        raise VisualTargetExampleError("The approved example mask is not a supported image.")
    _validate_mask(mask, image.shape[:2])
    grayscale = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    resized_image = cv2.resize(grayscale, (_DESCRIPTOR_SIZE, _DESCRIPTOR_SIZE), interpolation=cv2.INTER_AREA)
    resized_mask = cv2.resize(mask, (_DESCRIPTOR_SIZE, _DESCRIPTOR_SIZE), interpolation=cv2.INTER_AREA)
    normalized_mask = resized_mask.astype(np.float32) / 255.0
    appearance = (resized_image.astype(np.float32) / 255.0) * normalized_mask
    norm = float(np.linalg.norm(appearance))
    normalized_appearance = appearance / norm if norm else appearance
    return np.concatenate(
        (normalized_appearance.reshape(-1), normalized_mask.reshape(-1))
    )


def _descriptor_distance(left: np.ndarray, right: np.ndarray) -> float:
    return float(np.mean(np.abs(left - right)))
