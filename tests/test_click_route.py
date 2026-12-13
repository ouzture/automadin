"""Check ordered route execution with synthetic images and no real input."""

from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from automadin.execution.context import FlowContext
from automadin.execution.handlers import route
from automadin.models.device import AndroidDevice, DeviceSession
from automadin.models.flow import AutomationFlow, FlowCommand
from automadin.services.database import DatabaseService
from automadin.services.falling_target_decision import projection


@pytest.mark.parametrize("mode", ["still", "live", "click"])
def test_first_qualifying_destination_uses_first_start_and_passes_through_target(tmp_path, monkeypatch, mode):
    preview = mode != "click"
    database = DatabaseService(str(tmp_path / "route.db"))
    rng = np.random.default_rng(6)
    frame = np.zeros((150, 240, 3), np.uint8)
    centers = {
        "start-1": (20, 80), "start-2": (20, 32), "pass": (100, 80),
        "off-route": (160, 32), "far": (215, 80), "near": (145, 80),
    }
    for name, (x, y) in centers.items():
        image = rng.integers(0, 255, (14, 14, 3), np.uint8)
        frame[y-7:y+7, x-7:x+7] = image
        database.save_image(name, cv2.imencode(".png", image)[1].tobytes())
    command = FlowCommand("click_route", params={
        "start_source": "images", "route_start_images": ["start-1", "start-2"],
        "route_pass_images": ["pass"], "images": ["off-route", "far", "near"],
        "route_tolerance": 1, "preview_only": preview,
    })
    try:
        ctx = FlowContext(DeviceSession(device=AndroidDevice("synthetic")))
        ctx._executor = SimpleNamespace(_db=database)
        ctx.route_live_preview = mode == "live"
        frames = []
        clock = [100.0]
        if mode == "live":
            def advance(_seconds):
                frames.append(ctx.route_preview_frame)
                clock[0] += .2
                if len(frames) == 3:
                    ctx.stop()
                return not ctx.is_stopped
            monkeypatch.setattr(route, "monotonic", lambda: clock[0])
            ctx.interruptible_sleep = advance
        clicks = []
        monkeypatch.setattr(route, "_take_screenshot_for_device", lambda _: cv2.imencode(".png", frame)[1].tobytes())
        monkeypatch.setattr(route, "_perform_click_at", lambda _, x, y: clicks.append((x, y)))
        route.handle_click_route(command, ctx)
        if preview:
            assert not clicks
            if mode == "live":
                assert len(frames) == 3 and all(item[2] == "far" for item in frames)
                assert frames[0] is not frames[-1]
                screenshot = frames[-1][0]
            else:
                screenshot = ctx.route_preview_screenshot
            output = cv2.imdecode(np.frombuffer(screenshot, np.uint8), cv2.IMREAD_COLOR)
            assert tuple(output[80, 215]) == (255, 100, 255)
        else:
            assert clicks == [(215, 80)]

        database.save_flow("Synthetic route", AutomationFlow("Synthetic route", [command]))
        assert database.image_references("pass") == ["Synthetic route"]
        assert database.rename_image("pass", "pass-renamed")
        assert database.load_flow("Synthetic route").commands[0].params["route_pass_images"] == ["pass-renamed"]
    finally:
        database.close()


@pytest.mark.parametrize("through", [(0, 0), (10, 0), (-1, 0), (11, 0), (5, 3)])
def test_route_rejects_endpoints_and_points_outside_the_corridor(through):
    assert not route._passes_through((0, 0), through, (10, 0), 2)


def test_route_projection_allows_travel_beyond_target_width_with_bounded_error():
    bounds = (0, 0, 540, 960)
    history = [(1, 100, 200), (1.05, 100, 220), (1.1, 100, 240)]
    packet = (None, 1.1, None, None, (100, 240, 20, 20, True), None, None, history)
    with pytest.raises(ValueError, match="target size"):
        projection(packet, 1.1, .1, .02, bounds)
    x, y, *_ = projection(packet, 1.1, .1, .02, bounds, route_tolerance=16)
    assert (x, y) == pytest.approx((100, 280))
    with pytest.raises(ValueError, match="route tolerance"):
        projection(packet, 1.1, .1, .04, bounds, route_tolerance=12)


@pytest.mark.parametrize("region_mode", ["fixed", "image_anchor"])
def test_destination_region_and_color_do_not_scope_start_or_pass_through(region_mode):
    rng = np.random.default_rng(37)
    frame = np.zeros((150, 240, 3), np.uint8)
    red = rng.integers(45, 235, (18, 18), np.uint8)
    destination = np.zeros((18, 18, 3), np.uint8)
    destination[:, :, 2] = red
    lookalike = np.zeros_like(destination)
    lookalike[:, :, 1] = np.rint(red * .299 / .587).astype(np.uint8)
    start = rng.integers(10, 220, (18, 18, 3), np.uint8)
    through = rng.integers(10, 220, (18, 18, 3), np.uint8)
    for x, patch in ((20, start), (70, through), (110, destination), (160, lookalike), (205, destination)):
        frame[71:89, x-9:x+9] = patch
    images = {name: (image, None, "") for name, image in (
        ("start", start), ("through", through), ("color example", destination),
    )}
    cmd = FlowCommand("click_route", params={
        "search_region_mode": region_mode, "search_coordinate_unit": "pixels",
        "search_start_x": 140, "search_end_x": 230, "search_start_y": 65, "search_end_y": 95,
        "search_anchor": "center", "search_offset_x": 120, "search_offset_y": -15,
        "search_region_width": 90, "search_region_height": 30,
    })
    ctx = FlowContext(DeviceSession(device=AndroidDevice("synthetic")))
    matcher = route.RouteMatcher(
        images, ["start"], ["through"], ["color example"], None, .9, 2,
        command=cmd, anchor_names=["start"], color_match=True, color_tolerance=.01,
    )
    evidence = route.RouteEvidence()
    qualified, _ = matcher.evaluate(ctx, frame, evidence=evidence)
    assert qualified is not None
    assert qualified.start == (20, 80)
    assert qualified.through == (70, 80)
    assert qualified.destination == (205, 80)
    assert evidence.destinations == [(205, 80)]

    frame[71:89, 196:214] = 0
    rejected, status = matcher.evaluate(ctx, frame)
    assert rejected is None
    assert "confidence" in status
