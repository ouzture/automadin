from uuid import uuid4

import cv2
import numpy as np
import pytest

from automadin.models.visual_target_profile import VisualTargetProfile
from automadin.services.database import DatabaseService
from automadin.services.falling_target_trial import Tracker


def test_mode_round_trip_and_legacy_default(tmp_path):
    db = DatabaseService(str(tmp_path / "synthetic.db"))
    try:
        profile = VisualTargetProfile(
            profile_id=str(uuid4()), name="Synthetic", recognition_mode="falling_v1",
            search_policy={"mode": "fixed_region", "region": (0.1, 0.2, 0.9, 0.8)},
        )
        db.save_visual_target_profile(profile)
        loaded = db.load_visual_target_profile_by_id(profile.profile_id)
        assert loaded.recognition_mode == "falling_v1"
        assert loaded.search_policy == profile.search_policy
        old_data = profile.to_data_dict()
        old_data.pop("recognition_mode")
        assert VisualTargetProfile.from_data_dict(old_data).recognition_mode == "legacy"
    finally:
        db.close()


def test_extracted_tracker_observes_downward_motion_inside_bounds():
    target = np.random.default_rng(7).integers(0, 256, (12, 12), dtype=np.uint8)
    tracker = Tracker(target, (100, 100, 3), (20, 10, 80, 90))
    for index in range(3):
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        frame[20 + index * 4:32 + index * 4, 40:52] = cv2.cvtColor(target, cv2.COLOR_GRAY2BGR)
        result, _ = tracker.evaluate(frame, index * .1, .1)
    assert result is not None and result[4]
    assert result[:2] == pytest.approx((46, 34), abs=1)
