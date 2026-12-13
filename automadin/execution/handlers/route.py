"""Click the first ordered destination whose route passes through a target."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from math import isfinite
from time import monotonic

import cv2
import numpy as np

from automadin.engine.device_controller import get_device_controller
from automadin.execution.executor import CommandNotMatched, NonRetryableCommandError
from automadin.execution.handlers.actions import _perform_click_at
from automadin.execution.handlers.detection import _take_screenshot_for_device
from automadin.execution.handlers.visual_target import _scalar
from automadin.models.device import AndroidDevice
from automadin.models.typed_value import ValueType
from automadin.services.falling_target_decision import MOVING_PREVIEW_UNCERTAINTY, projection
from automadin.services.falling_target_session import FallingTargetSession, tracker_from_profile
from automadin.services.find_image import FindImageService
from automadin.services.image_search_region import ImageSearchRegionError, resolve_image_search_box
from automadin.services.screen_text_region import ScreenTextBox
from automadin.services.moving_target_input import MovingTargetInput
from automadin.services.visual_target_tracking import VisualTargetTemporalTracker, VisualTargetTrackingState


@dataclass(frozen=True)
class Route:
    start: tuple[int, int]
    through: tuple[float, float]
    destination: tuple[int, int]
    image: str


@dataclass
class RouteEvidence:
    start: tuple[int, int] | None = None
    targets: list[tuple[float, float]] = field(default_factory=list)
    destinations: list[tuple[int, int]] = field(default_factory=list)
    tracked_box: tuple[float, float, float, float] | None = None
    destination_region: ScreenTextBox | None = None


def _passes_through(start, through, end, tolerance):
    dx, dy = end[0] - start[0], end[1] - start[1]
    tx, ty = through[0] - start[0], through[1] - start[1]
    length_squared = dx * dx + dy * dy
    dot = tx * dx + ty * dy
    return (0 < dot < length_squared
            and (tx * dy - ty * dx) ** 2 <= tolerance ** 2 * length_squared)


def _image_names(cmd, ctx, key):
    return [ctx.interpolate(item) for item in (cmd.params.get(key) or []) if item]


def _load_images(database, names):
    images = {}
    for name in dict.fromkeys(names):
        asset = database.load_image_asset(name)
        if asset is None:
            raise RuntimeError(f"Route image '{name}' is missing.")
        image = cv2.imdecode(np.frombuffer(asset.data, np.uint8), cv2.IMREAD_COLOR)
        if image is None or image.size == 0:
            raise RuntimeError(f"Route image '{name}' could not be decoded.")
        images[name] = (image, asset.source_surface_size, asset.source_coordinate_space)
    return images


class RouteMatcher:
    def __init__(self, images, starts, through, destinations, fixed_start, threshold, tolerance,
                 *, command, anchor_names, color_match, color_tolerance):
        self._images = images
        self._starts, self._through, self._destinations = starts, through, destinations
        self._fixed_start = fixed_start
        self._threshold, self._tolerance = threshold, tolerance
        self._matcher = FindImageService()
        self._command = command
        self._anchor_names = anchor_names
        self._color_match, self._color_tolerance = color_match, color_tolerance
        self._geometry = None
        self._templates = {}

    def evaluate(self, ctx, frame, *, device_size=None, visual_point=None, evidence=None):
        height, width = frame.shape[:2]
        geometry = (width, height, device_size)
        if geometry != self._geometry:
            self._geometry = geometry
            self._templates.clear()

        def template(name):
            if name in self._templates:
                return self._templates[name]
            image, reference, space = self._images[name]
            surface = device_size or (width, height)
            scale_x = scale_y = 1.0
            if ctx.resolution_scaling_active:
                transform = ctx.resolution_transform(surface, reference_size=reference)
                if transform.scale_pixel_geometry:
                    scale_x, scale_y = transform.x_scale, transform.y_scale
            if device_size is not None:
                # Captured Android crops normally use display pixels; old crops
                # without a reference size use the current display as baseline.
                if reference and space in ("", "android_display") and not ctx.resolution_scaling_active:
                    scale_x, scale_y = surface[0] / reference[0], surface[1] / reference[1]
                scale_x *= width / surface[0]
                scale_y *= height / surface[1]
            if (scale_x, scale_y) != (1.0, 1.0):
                h, w = image.shape[:2]
                size = (max(1, round(w * scale_x)), max(1, round(h * scale_y)))
                image = cv2.resize(image, size, interpolation=cv2.INTER_AREA if max(scale_x, scale_y) < 1 else cv2.INTER_LINEAR)
            self._templates[name] = image
            return image

        if self._fixed_start is not None:
            x, y = self._fixed_start
            start = (round(x * (width - 1) / 100), round(y * (height - 1) / 100))
        else:
            start = None
            for name in self._starts:
                match = self._matcher.find(frame, template(name), self._threshold)
                if match is not None:
                    start = (match.center_x, match.center_y)
                    break
        if evidence is not None:
            evidence.start = start
        elif start is None:
            return None, "Start image not found."
        targets = [visual_point] if visual_point is not None else []
        for name in self._through:
            matches = self._matcher.find_all(frame, template(name), self._threshold, max_matches=32)
            targets.extend((match.center_x, match.center_y) for match in matches)
        if evidence is not None:
            evidence.targets = targets
        elif not targets:
            return None, "Pass-through target not found."
        tolerance = width * self._tolerance / 100
        search_frame = frame
        offset_x = offset_y = 0
        if self._command.params.get("search_region_mode", "full") != "full":
            surface = device_size or (width, height)
            scale_x = scale_y = 1.0
            if ctx.resolution_scaling_active:
                transform = ctx.resolution_transform(surface)
                if transform.scale_pixel_geometry:
                    scale_x, scale_y = transform.x_scale, transform.y_scale
            pixel_scale = scale_x * width / surface[0], scale_y * height / surface[1]

            def match_anchor(name):
                return self._matcher.find(
                    frame, template(name),
                    float(_scalar(self._command, ctx, "search_anchor_threshold", ValueType.NUMBER, .9)),
                    bool(_scalar(self._command, ctx, "search_anchor_color_match", ValueType.BOOLEAN, False)),
                    float(_scalar(self._command, ctx, "search_anchor_color_tolerance", ValueType.NUMBER, .3)),
                )

            try:
                bounds, _, _ = resolve_image_search_box(
                    (width, height), self._command.params,
                    resolve_value=lambda name, default, kind: _scalar(self._command, ctx, name, kind, default),
                    anchor_image_names=self._anchor_names, pixel_scale=pixel_scale, match_image=match_anchor,
                )
            except ImageSearchRegionError as exc:
                return None, str(exc)
            search_frame = frame[bounds.top:bounds.bottom, bounds.left:bounds.right]
            offset_x, offset_y = bounds.left, bounds.top
            if evidence is not None:
                evidence.destination_region = bounds

        matched_destination = False
        for name in self._destinations:
            if ctx.is_stopped:
                break
            matches = self._matcher.find_all(
                search_frame, template(name), self._threshold,
                color_match=self._color_match, color_tolerance=self._color_tolerance, max_matches=32,
            )
            for match in matches:
                matched_destination = True
                end = (match.center_x + offset_x, match.center_y + offset_y)
                if evidence is not None:
                    evidence.destinations.append(end)
                for point in targets:
                    if start is not None and _passes_through(start, point, end, tolerance):
                        return Route(start, point, end, name), "Route found."
        if start is None:
            return None, "Start image not found."
        if not targets:
            return None, "Pass-through target not found."
        if not matched_destination:
            return None, "No destination image met the image confidence threshold."
        return None, "No matching destination lies beyond the target within the route tolerance."


def _preview_frame(frame, route, message, *, evidence=None):
    canvas = frame.copy()
    if evidence is not None:
        if evidence.destination_region is not None:
            box = evidence.destination_region
            cv2.rectangle(canvas, (box.left, box.top), (box.right - 1, box.bottom - 1), (80, 225, 130), 1)
        for point in evidence.destinations:
            cv2.circle(canvas, point, 6, (80, 225, 130), 2, cv2.LINE_AA)
        if evidence.start is not None:
            cv2.circle(canvas, evidence.start, 7, (60, 220, 255), 2, cv2.LINE_AA)
        for point in evidence.targets:
            cv2.circle(canvas, tuple(round(value) for value in point), 8, (255, 230, 45), 2, cv2.LINE_AA)
        if evidence.tracked_box is not None:
            x, y, width, height = evidence.tracked_box
            cv2.rectangle(canvas, (round(x - width / 2), round(y - height / 2)),
                          (round(x + width / 2), round(y + height / 2)), (255, 230, 45), 2)
    if route is not None:
        color = (60, 220, 255)
        cv2.line(canvas, route.start, route.destination, color, 2, cv2.LINE_AA)
        cv2.circle(canvas, route.start, 6, color, 2)
        cv2.circle(canvas, tuple(round(value) for value in route.through), 8, (255, 230, 45), 2)
        cv2.drawMarker(canvas, route.destination, (255, 100, 255), cv2.MARKER_CROSS, 25, 3)
        for label, point in (("Start", route.start), ("Click", route.destination)):
            if canvas.shape[0] < 24:
                break
            x, y = point
            cv2.putText(canvas, label, (max(0, min(x + 8, canvas.shape[1] - 42)), max(17, y - 8)),
                        cv2.FONT_HERSHEY_SIMPLEX, .48, color, 1, cv2.LINE_AA)
    if message:
        cv2.putText(canvas, message, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, .48, (255, 255, 255), 1, cv2.LINE_AA)
    ok, png = cv2.imencode(".png", canvas)
    return png.tobytes() if ok else None


def handle_click_route(cmd, ctx):
    database = ctx._executor._db
    if database is None:
        raise RuntimeError("Image library is unavailable.")
    preview = bool(_scalar(cmd, ctx, "preview_only", ValueType.BOOLEAN, True))
    fixed = cmd.params.get("start_source", "position") == "position"
    starts = [] if fixed else _image_names(cmd, ctx, "route_start_images")
    use_profile = cmd.params.get("pass_source", "images") == "visual_target"
    through = [] if use_profile else _image_names(cmd, ctx, "route_pass_images")
    destinations = _image_names(cmd, ctx, "images")
    if (not fixed and not starts) or (not use_profile and not through) or not destinations:
        raise RuntimeError("Choose images for each image group used by the route.")
    fixed_start = None
    if fixed:
        fixed_start = tuple(float(_scalar(cmd, ctx, key, ValueType.NUMBER, 50)) for key in ("start_x", "start_y"))
        if not all(isfinite(value) and 0 <= value <= 100 for value in fixed_start):
            raise RuntimeError("The start position must be inside the screen (0 to 100%).")

    profile = None
    if use_profile:
        profile = database.load_visual_target_profile_by_id(cmd.params.get("target_profile", ""))
        if profile is None:
            raise RuntimeError("Choose a saved pass-through visual target.")
    moving = profile is not None and profile.recognition_mode == "falling_v1"
    if moving and not isinstance(ctx.session.device, AndroidDevice):
        raise RuntimeError("This moving visual target requires an Android stream.")

    threshold = float(_scalar(cmd, ctx, "threshold", ValueType.NUMBER, .9))
    tolerance = float(_scalar(cmd, ctx, "route_tolerance", ValueType.NUMBER, 3))
    lead = int(_scalar(cmd, ctx, "intercept_delay_ms", ValueType.DURATION_MS, 100)) / 1000
    timeout = int(_scalar(cmd, ctx, "timeout_ms", ValueType.DURATION_MS, 5000)) / 1000
    if not (0 < threshold <= 1 and 0 < tolerance <= 50 and 0 <= lead <= .3 and timeout > 0):
        raise RuntimeError("Check the confidence, route tolerance, intercept delay and timeout.")
    anchors = (_image_names(cmd, ctx, "search_anchor_images")
               if cmd.params.get("search_region_mode") == "image_anchor" else [])
    color_match = bool(_scalar(cmd, ctx, "color_match", ValueType.BOOLEAN, False))
    color_tolerance = float(_scalar(cmd, ctx, "color_tolerance", ValueType.NUMBER, .3))
    matcher = RouteMatcher(
        _load_images(database, starts + through + destinations + anchors), starts, through,
        destinations, fixed_start, threshold, tolerance, command=cmd, anchor_names=anchors,
        color_match=color_match, color_tolerance=color_tolerance,
    )
    static_tracker = VisualTargetTemporalTracker(profile) if profile is not None and not moving else None
    session = ctx.session
    controller = get_device_controller(session)
    adb = session.get_data("adb_data") if moving else None
    if moving and (not adb or not adb.get("adb_path") or not adb.get("device_id")):
        raise RuntimeError("Connect an Android device to track the pass-through target.")
    source = (str(adb["adb_path"]), str(adb["device_id"])) if moving else None

    live = preview and ctx.route_live_preview
    deadline = float("inf") if live else monotonic() + timeout
    next_preview_frame = 0.0

    def publish(frame, message, evidence, route=None):
        nonlocal next_preview_frame
        if evidence is None or ctx.is_stopped:
            return
        png = _preview_frame(frame, route, "", evidence=evidence)
        if png is not None:
            ctx.route_preview_frame = (png, message, route.image if route else None)
        next_preview_frame = monotonic() + .10

    def show_tracking(frame, message, evidence, device_size):
        if evidence is not None:
            matcher.evaluate(ctx, frame, device_size=device_size, evidence=evidence)
            publish(frame, message, evidence)

    last_frame, last_message = None, "Waiting for a screen frame."
    tracker = last_sequence = tracker_generation = None
    route_failure = None
    with ExitStack() as stack:
        stream = input_channel = None
        if moving:
            stream = FallingTargetSession(*source)
            stack.callback(stream.close)
            stream.start()
            if not preview:
                input_channel = MovingTargetInput(*source)
                stack.callback(input_channel.close)
                try:
                    input_channel.probe()
                except (OSError, RuntimeError) as exc:
                    raise RuntimeError("Android's fast swipe channel could not be opened.") from exc
        while not ctx.is_stopped and monotonic() < deadline:
            frame_time = monotonic()
            if (ctx.session is not session or get_device_controller(session) is not controller
                    or (moving and (session.get_data("adb_data") is not adb
                                    or (str(adb.get("adb_path")), str(adb.get("device_id"))) != source))):
                raise RuntimeError("The active device changed during route search.")
            if stream is not None:
                generation, item = stream.snapshot()
                if generation != tracker_generation:
                    tracker, last_sequence, tracker_generation = None, None, generation
                if item is None or item[0] == last_sequence:
                    ctx.interruptible_sleep(.015)
                    continue
                last_sequence, frame_time, frame = item
                device_size = stream.display_size()
            else:
                png = _take_screenshot_for_device(ctx)
                frame = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR) if png else None
                if frame is None:
                    raise RuntimeError("Could not capture the route screen.")
                device_size = None
            last_frame = frame

            evidence = RouteEvidence() if live and monotonic() >= next_preview_frame else None
            visual_point = None
            route_width = frame.shape[1] * tolerance / 100
            if stream is not None:
                if tracker is None:
                    tracker = tracker_from_profile(profile, frame.shape)
                result, last_message = tracker.evaluate(frame, frame_time, .04)
                if evidence is not None and result is not None:
                    evidence.tracked_box = result[:4]
                if result is None or not result[4]:
                    show_tracking(frame, last_message, evidence, device_size)
                    continue
                packet = (None, frame_time, last_sequence, frame_time, result, None, generation, tracker.history)
                try:
                    visual_point = projection(
                        packet, monotonic(), lead, MOVING_PREVIEW_UNCERTAINTY, tracker.bounds,
                        any_direction=tracker.motion_matching, route_tolerance=route_width,
                    )[:2]
                except ValueError as exc:
                    route_failure = f"Pass-through target tracked, but {exc}."
                    show_tracking(frame, route_failure, evidence, device_size)
                    continue
            elif static_tracker is not None:
                result = static_tracker.observe_frame(png, frame_time, is_cancelled=lambda: ctx.is_stopped)
                if result.state is not VisualTargetTrackingState.CONFIRMED or result.candidate is None:
                    last_message = "Waiting for the pass-through target."
                    show_tracking(frame, last_message, evidence, device_size)
                    ctx.interruptible_sleep(.03)
                    continue
                target = result.candidate
                visual_point = (target.x + target.width / 2, target.y + target.height / 2)

            route, last_message = matcher.evaluate(
                ctx, frame, device_size=device_size, visual_point=visual_point, evidence=evidence,
            )
            if route is None:
                route_failure = last_message
                publish(frame, last_message, evidence)
                ctx.interruptible_sleep(.015 if moving else .06)
                continue
            if stream is not None:
                try:
                    # Recheck the selected route with a fresh projection after image matching.
                    point = projection(packet, monotonic(), lead, MOVING_PREVIEW_UNCERTAINTY, tracker.bounds,
                                       any_direction=tracker.motion_matching, route_tolerance=route_width)[:2]
                    if monotonic() - frame_time > .18 or not _passes_through(
                        route.start, point, route.destination, route_width,
                    ):
                        route_failure = "The route changed while it was being checked."
                        publish(frame, route_failure, evidence)
                        continue
                    mapped = stream.device_point(route.destination, generation=generation, sequence=last_sequence, max_frame_lag=4)
                    route = Route(route.start, point, route.destination, route.image)
                except (ValueError, RuntimeError):
                    route_failure = "The route changed while it was being checked."
                    publish(frame, route_failure, evidence)
                    continue
            else:
                mapped = route.destination
            if ctx.is_stopped or monotonic() >= deadline:
                break
            if ctx.session is not session or get_device_controller(session) is not controller or (
                moving and (session.get_data("adb_data") is not adb
                            or (str(adb.get("adb_path")), str(adb.get("device_id"))) != source)
            ):
                raise RuntimeError("The active device changed before the route click.")

            if live:
                if evidence is None and (ctx.route_preview_frame is None or ctx.route_preview_frame[2] is None):
                    evidence = RouteEvidence()
                publish(frame, f"Would click {route.image}.", evidence, route)
                ctx.interruptible_sleep(.015 if moving else .06)
                continue
            if preview:
                ctx.route_preview_screenshot = _preview_frame(frame, route, "Preview: click at the cross")
                if ctx.listener:
                    ctx.listener.on_log(f"Route preview would click '{route.image}' at {mapped}.")
                return
            try:
                if input_channel is not None:
                    input_channel.swipe_once(*mapped)
                else:
                    _perform_click_at(ctx, *mapped)
                if ctx.listener:
                    ctx.listener.on_log(f"Route clicked '{route.image}' at {mapped}.")
            except Exception as exc:
                raise NonRetryableCommandError("Route click delivery is uncertain. It will not be repeated.") from exc
            return

    if ctx.is_stopped:
        return
    last_message = route_failure or last_message
    if preview:
        if last_frame is not None:
            ctx.route_preview_screenshot = _preview_frame(last_frame, None, last_message)
        if ctx.listener:
            ctx.listener.on_log(f"Route preview: {last_message}")
        return
    raise CommandNotMatched(last_message)
