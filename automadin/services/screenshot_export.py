"""Screenshot export naming and crop geometry shared by execution and preview."""

from datetime import datetime
from io import BytesIO
from pathlib import Path
import re

from PIL import Image

from automadin.services.screen_text_region import ScreenTextBox, resolve_fixed_box


REGION_FIELDS = ("capture_left", "capture_top", "capture_right", "capture_bottom")


def screenshot_box(params, size):
    """Resolve a saved region against the current screenshot dimensions."""
    if params.get("capture_mode", "full") == "full":
        return ScreenTextBox(0, 0, *size)
    try:
        values = tuple(params[name] for name in REGION_FIELDS)
        return resolve_fixed_box(*values, unit="percent", surface_size=size)
    except (KeyError, ValueError) as exc:
        raise ValueError("Choose a capture region with positive width and height inside the screen.") from exc


def crop_screenshot(screenshot, params):
    if params.get("capture_mode", "full") == "full":
        return screenshot
    with Image.open(BytesIO(screenshot)) as image:
        box = screenshot_box(params, image.size)
        cropped = image.crop((box.left, box.top, box.right, box.bottom))
        with BytesIO() as output:
            cropped.save(output, format="PNG")
            return output.getvalue()


def save_directory(params):
    raw = str(params.get("save_path") or "").strip()
    if not raw:
        raise ValueError("Choose a screenshot save folder.")
    directory = Path(raw).expanduser()
    if not directory.is_dir():
        raise ValueError(f"Screenshot folder does not exist: {raw}")
    return directory.resolve()


def filename_prefix(value):
    prefix = str(value or "").strip()
    if len(prefix) > 100 or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in prefix):
        raise ValueError("Use a filename prefix of up to 100 characters without path separators or Windows filename symbols.")
    return prefix + "_" if prefix and not prefix.endswith("_") else prefix


def screenshot_paths(directory, params, device, *, now=None):
    """Yield collision-safe candidate names in selection order."""
    mode = params.get("filename_mode", "device_timestamp")
    now = now or datetime.now()
    if mode == "device_timestamp":
        device_text = getattr(device, "name", None) or getattr(device, "id", None) or "device"
        name = re.sub(r"[^\w\-]", "_", str(device_text)).strip("_") or "device"
        stem = f"{name}-{now:%Y%m%d_%H%M%S_%f}"
    else:
        prefix = filename_prefix(params.get("filename_prefix"))
        if mode == "sequence":
            pattern = re.compile(re.escape(prefix) + r"(\d{3,})\.png", re.IGNORECASE | re.ASCII)
            number = max((int(match[1]) for file in directory.iterdir()
                          if (match := pattern.fullmatch(file.name))), default=0) + 1
            while True:
                yield directory / f"{prefix}{number:03d}.png"
                number += 1
        if mode != "timestamp":
            raise ValueError("Choose a supported screenshot filename mode.")
        stem = f"{prefix}{now:%Y%m%d_%H%M%S}"
    yield directory / f"{stem}.png"
    suffix = 2
    while True:
        yield directory / f"{stem}_{suffix:02d}.png"
        suffix += 1


def next_screenshot_path(params, device=None):
    directory = save_directory(params)
    return next(path for path in screenshot_paths(directory, params, device) if not path.exists())


def write_screenshot(screenshot, params, device):
    directory = save_directory(params)
    for path in screenshot_paths(directory, params, device):
        try:
            file = path.open("xb")
        except FileExistsError:
            continue
        try:
            with file:
                file.write(screenshot)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path
    raise AssertionError("Screenshot filename generation ended unexpectedly.")
