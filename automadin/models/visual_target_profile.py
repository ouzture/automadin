"""Versioned, reusable visual-target profile domain models.

The profile owns its cropped examples.  It deliberately does not retain full
teaching frames, source paths, or capture recordings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from automadin.models.resource_path import normalize_resource_path, resource_path_error


VISUAL_TARGET_PROFILE_FORMAT_VERSION = 1
MAX_POSITIVE_EXAMPLES = 48
MAX_NEGATIVE_EXAMPLES = 16
_APPEARANCES = frozenset({"same", "changes_slightly", "animated"})
_ROTATIONS = frozenset({"none", "some", "any_angle"})
_SIZES = frozenset({"same", "may_change"})
_MOVEMENTS = frozenset({"stationary", "moves", "moves_quickly"})
_PROVENANCE = frozenset({"manual", "tracked", "promoted_test", "synthetic_rotation"})


def _uuid(value: str | None = None) -> str:
    try:
        parsed = UUID(str(value)) if value else uuid4()
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Visual target identifiers must be UUIDs.") from exc
    return str(parsed)


def _enum_policy(
    data: object,
    defaults: dict[str, str],
    allowed: dict[str, frozenset[str]],
) -> dict[str, str]:
    values = dict(defaults)
    if data is not None:
        if not isinstance(data, dict):
            raise ValueError("Visual target policy data must be an object.")
        unexpected = set(data).difference(allowed)
        if unexpected:
            raise ValueError("Visual target policy contains unsupported fields.")
        values.update({str(key): str(value) for key, value in data.items()})
    for key, choices in allowed.items():
        if values.get(key) not in choices:
            raise ValueError(f"Visual target policy '{key}' is invalid.")
    return values


def _normalized_box(value: object, *, label: str) -> tuple[float, float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError(f"{label} must be a normalized rectangle.")
    try:
        left, top, right, bottom = (float(item) for item in value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a normalized rectangle.") from exc
    if not 0 <= left < right <= 1 or not 0 <= top < bottom <= 1:
        raise ValueError(f"{label} must have positive area inside the surface.")
    return left, top, right, bottom


def _search_policy(data: object) -> dict[str, object]:
    values: dict[str, object] = {"mode": "full_surface", "region": None}
    if data is not None:
        if not isinstance(data, dict) or set(data).difference({"mode", "region"}):
            raise ValueError("Visual target search policy is invalid.")
        values.update(data)
    mode = values["mode"]
    if mode not in {"full_surface", "fixed_region"}:
        raise ValueError("Visual target search policy mode is invalid.")
    region = values["region"]
    if mode == "fixed_region":
        values["region"] = _normalized_box(region, label="Search region")
    elif region is not None:
        raise ValueError("A full-surface search cannot define a fixed region.")
    return values


def _click_policy(data: object) -> dict[str, object]:
    values: dict[str, object] = {
        "mode": "current_position",
        "safe_point": (0.5, 0.5),
    }
    if data is not None:
        if not isinstance(data, dict) or set(data).difference({"mode", "safe_point"}):
            raise ValueError("Visual target click policy is invalid.")
        values.update(data)
    if values["mode"] not in {"current_position", "lead"}:
        raise ValueError("Visual target click policy mode is invalid.")
    point = values["safe_point"]
    if not isinstance(point, (list, tuple)) or len(point) != 2:
        raise ValueError("Safe click point must be normalized coordinates.")
    try:
        x, y = (float(item) for item in point)
    except (TypeError, ValueError) as exc:
        raise ValueError("Safe click point must be normalized coordinates.") from exc
    if not 0 <= x <= 1 or not 0 <= y <= 1:
        raise ValueError("Safe click point must be inside the target.")
    values["safe_point"] = (x, y)
    return values


@dataclass(frozen=True, slots=True)
class VisualTargetExample:
    example_id: str
    png_bytes: bytes
    mask_png_bytes: bytes
    source_width: int
    source_height: int
    target_box: tuple[float, float, float, float]
    observed_at_offset_ms: int | None = None
    pinned: bool = False
    provenance: str = "manual"

    def __post_init__(self) -> None:
        object.__setattr__(self, "example_id", _uuid(self.example_id))
        if not isinstance(self.png_bytes, bytes) or not self.png_bytes:
            raise ValueError("Visual target examples require PNG bytes.")
        if not isinstance(self.mask_png_bytes, bytes) or not self.mask_png_bytes:
            raise ValueError("Visual target examples require mask PNG bytes.")
        if self.source_width <= 0 or self.source_height <= 0:
            raise ValueError("Visual target example source dimensions must be positive.")
        if len(self.target_box) != 4 or any(
            not isinstance(value, (int, float)) or not 0.0 <= value <= 1.0
            for value in self.target_box
        ):
            raise ValueError("Visual target example bounds must be normalized values.")
        left, top, right, bottom = self.target_box
        if left >= right or top >= bottom:
            raise ValueError("Visual target example bounds must have positive area.")
        if self.observed_at_offset_ms is not None and self.observed_at_offset_ms < 0:
            raise ValueError("Visual target example time offset cannot be negative.")
        if self.provenance not in _PROVENANCE:
            raise ValueError("Visual target example provenance is invalid.")


@dataclass(slots=True)
class VisualTargetProfile:
    profile_id: str
    name: str
    format_version: int = VISUAL_TARGET_PROFILE_FORMAT_VERSION
    variation_policy: dict[str, str] = field(default_factory=dict)
    search_policy: dict[str, object] = field(default_factory=dict)
    tracking_policy: dict[str, str] = field(default_factory=dict)
    click_policy: dict[str, object] = field(default_factory=dict)
    positive_examples: list[VisualTargetExample] = field(default_factory=list)
    negative_examples: list[VisualTargetExample] = field(default_factory=list)
    recognition_mode: str = "legacy"

    def __post_init__(self) -> None:
        self.profile_id = _uuid(self.profile_id)
        self.name = normalize_resource_path(self.name)
        if error := resource_path_error(self.name):
            raise ValueError(error)
        if self.format_version != VISUAL_TARGET_PROFILE_FORMAT_VERSION:
            raise ValueError("Unsupported visual target profile format version.")
        if self.recognition_mode not in {"legacy", "falling_v1"}:
            raise ValueError("Unsupported visual target recognition mode.")
        self.variation_policy = _enum_policy(
            self.variation_policy,
            {
                "appearance": "same",
                "rotation": "none",
                "size": "same",
                "movement": "stationary",
            },
            {
                "appearance": _APPEARANCES,
                "rotation": _ROTATIONS,
                "size": _SIZES,
                "movement": _MOVEMENTS,
            },
        )
        self.search_policy = _search_policy(self.search_policy)
        self.tracking_policy = _enum_policy(
            self.tracking_policy,
            {"mode": "confirm", "direction": "downward"},
            {
                "mode": frozenset({"immediate", "confirm"}),
                "direction": frozenset({"downward", "any", "upward", "rightward", "leftward"}),
            },
        )
        self.click_policy = _click_policy(self.click_policy)
        self._validate_examples()

    def _validate_examples(self) -> None:
        if len(self.positive_examples) > MAX_POSITIVE_EXAMPLES:
            raise ValueError(
                f"A visual target profile can contain at most {MAX_POSITIVE_EXAMPLES} target examples."
            )
        if len(self.negative_examples) > MAX_NEGATIVE_EXAMPLES:
            raise ValueError(
                f"A visual target profile can contain at most {MAX_NEGATIVE_EXAMPLES} look-alike examples."
            )
        all_ids = [example.example_id for example in (*self.positive_examples, *self.negative_examples)]
        if len(all_ids) != len(set(all_ids)):
            raise ValueError("Visual target example IDs must be unique within a profile.")

    def to_data_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "format_version": self.format_version,
            "recognition_mode": self.recognition_mode,
            "variation_policy": self.variation_policy,
            "search_policy": self.search_policy,
            "tracking_policy": self.tracking_policy,
            "click_policy": self.click_policy,
        }

    @classmethod
    def from_data_dict(
        cls,
        data: dict[str, Any],
        *,
        positive_examples: list[VisualTargetExample] | None = None,
        negative_examples: list[VisualTargetExample] | None = None,
    ) -> VisualTargetProfile:
        return cls(
            profile_id=str(data.get("profile_id", "")),
            name=str(data.get("name", "")),
            format_version=int(data.get("format_version", 0)),
            recognition_mode=data.get("recognition_mode", "legacy"),
            variation_policy=data.get("variation_policy", {}),
            search_policy=data.get("search_policy", {}),
            tracking_policy=data.get("tracking_policy", {}),
            click_policy=data.get("click_policy", {}),
            positive_examples=list(positive_examples or ()),
            negative_examples=list(negative_examples or ()),
        )
