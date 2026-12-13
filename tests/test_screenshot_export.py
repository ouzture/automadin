"""Screenshot export naming, collision handling, and region behavior."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image
import pytest

from automadin.execution.context import FlowContext
from automadin.execution.handlers import detection
from automadin.models.device import AndroidDevice, DeviceSession
from automadin.models.flow import FlowCommand
from automadin.services import screenshot_export


def _image():
    with BytesIO() as output:
        image = Image.new("RGB", (200, 100), "blue")
        image.paste("red", (50, 25, 150, 75))
        image.save(output, format="PNG")
        return output.getvalue()


@pytest.mark.parametrize("prefix,expected", [("", "008.png"), ("page", "page_008.png")])
def test_sequence_resumes_from_existing_files(tmp_path, prefix, expected):
    (tmp_path / (f"{prefix}_007.png" if prefix else "007.png")).write_bytes(b"first")
    (tmp_path / "unrelated_100.png").touch()
    params = {"filename_mode": "sequence", "filename_prefix": prefix, "save_path": str(tmp_path)}
    assert screenshot_export.next_screenshot_path(params).name == expected
    assert screenshot_export.write_screenshot(_image(), params, None).name == expected


def test_parallel_exports_reserve_distinct_names(tmp_path):
    params = {"filename_mode": "sequence", "filename_prefix": "page", "save_path": str(tmp_path)}
    data = _image()
    with ThreadPoolExecutor(max_workers=6) as workers:
        paths = list(workers.map(lambda _: screenshot_export.write_screenshot(data, params, None), range(12)))
    assert sorted(path.name for path in paths) == [f"page_{index:03d}.png" for index in range(1, 13)]
    assert all(path.read_bytes() == data for path in paths)


def test_timestamp_collision_keeps_original(tmp_path, monkeypatch):
    class FixedClock:
        @staticmethod
        def now():
            return datetime(2026, 12, 11, 10, 12, 13)

    monkeypatch.setattr(screenshot_export, "datetime", FixedClock)
    params = {"filename_mode": "timestamp", "filename_prefix": "page", "save_path": str(tmp_path)}
    first = screenshot_export.write_screenshot(b"one", params, None)
    second = screenshot_export.write_screenshot(b"two", params, None)
    assert first.name == "page_20261211_101213.png" and first.read_bytes() == b"one"
    assert second.name == "page_20261211_101213_02.png" and second.read_bytes() == b"two"


def test_screenshot_exports_region_without_replacing_match_evidence(tmp_path, monkeypatch):
    data = _image()
    monkeypatch.setattr(detection, "_take_screenshot_for_device", lambda _: data)
    ctx = FlowContext(DeviceSession(device=AndroidDevice("synthetic")))
    command = FlowCommand("screenshot", params={
        "save_to_disk": True, "save_path": str(tmp_path), "filename_mode": "sequence",
        "saved_path_variable": "saved_file", "capture_mode": "region",
        "capture_left": 25, "capture_top": 25, "capture_right": 75, "capture_bottom": 75,
    })
    detection.handle_screenshot(command, ctx)
    output = Path(ctx.get_variable("saved_file"))
    assert output.name == "001.png"
    with Image.open(output) as cropped:
        assert cropped.size == (100, 50)
        assert cropped.getpixel((0, 0)) == (255, 0, 0)
    assert ctx._last_screenshot == data
    assert ctx.screenshot_export_preview == output.read_bytes()


def test_screenshot_rejects_invalid_prefix_and_region(tmp_path):
    params = {"filename_mode": "sequence", "filename_prefix": "../page", "save_path": str(tmp_path)}
    with pytest.raises(ValueError, match="prefix"):
        screenshot_export.next_screenshot_path(params)
    with pytest.raises(ValueError, match="Choose a capture region"):
        screenshot_export.crop_screenshot(_image(), {"capture_mode": "region"})
