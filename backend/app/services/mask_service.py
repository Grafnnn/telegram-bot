"""Optional user-photo edit mask preparation and validation."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from statistics import median
from uuid import uuid4

from fastapi import HTTPException, UploadFile, status
from PIL import Image, ImageDraw, ImageFilter, UnidentifiedImageError

from app.config import get_settings
from app.services.storage_service import resolve_upload_path

MASK_FOLDER = "user-photo-masks"
EDITABLE_ALPHA_THRESHOLD = 128
MASK_PRESET_CENTRAL_UPPER_GARMENT = "central_upper_garment"
MASK_PRESET_VISIBLE_INNER_TSHIRT = "visible_inner_tshirt"
MASK_PRESET_OPEN_OVERSHIRT_INNER_GARMENT = "open_overshirt_inner_garment"
ALLOWED_MASK_PRESETS = {
    MASK_PRESET_CENTRAL_UPPER_GARMENT,
    MASK_PRESET_VISIBLE_INNER_TSHIRT,
    MASK_PRESET_OPEN_OVERSHIRT_INNER_GARMENT,
}
GENERATED_MASK_LEFT_RATIO = 0.34
GENERATED_MASK_TOP_RATIO = 0.36
GENERATED_MASK_RIGHT_RATIO = 0.66
GENERATED_MASK_BOTTOM_RATIO = 0.68
ADAPTIVE_INNER_GARMENT_MIN_DIMENSION = 320
ADAPTIVE_INNER_GARMENT_SEED_LEFT_RATIO = 0.46
ADAPTIVE_INNER_GARMENT_SEED_RIGHT_RATIO = 0.54
ADAPTIVE_INNER_GARMENT_SEED_TOP_RATIO = 0.43
ADAPTIVE_INNER_GARMENT_SEED_BOTTOM_RATIO = 0.50
ADAPTIVE_INNER_GARMENT_MAX_LUMA_DISTANCE = 72
ADAPTIVE_INNER_GARMENT_MAX_CHROMA_DISTANCE = 28
ADAPTIVE_INNER_GARMENT_MAX_SEED_LUMA_DEVIATION = 42
ADAPTIVE_INNER_GARMENT_MAX_SEED_CHROMA_DEVIATION = 22
ADAPTIVE_INNER_GARMENT_DARK_NEUTRAL_LUMA = 55
ADAPTIVE_INNER_GARMENT_DARK_NEUTRAL_CHROMA = 12
ADAPTIVE_INNER_GARMENT_MAX_ALLOWED_FILL_RATIO = 0.85
ADAPTIVE_INNER_GARMENT_MIN_PRIMARY_SEED_EDITABLE_RATIO = 0.25
LIGHT_INNER_GARMENT_SEED_LEFT_RATIO = 0.36
LIGHT_INNER_GARMENT_SEED_RIGHT_RATIO = 0.56
LIGHT_INNER_GARMENT_SEED_TOP_RATIO = 0.48
LIGHT_INNER_GARMENT_SEED_BOTTOM_RATIO = 0.78
ALLOWED_MASK_MODES = {"off", "provided", "mock", "provider"}
STRICT_MASK_REQUIRED_MESSAGE = "Для точной примерки нужна маска области одежды."
MASK_PROVIDER_NOT_CONFIGURED_MESSAGE = "Clothing mask provider is not configured yet."
INVALID_MASK_PRESET_MESSAGE = "Unsupported user photo mask preset."

MASK_ERROR_MESSAGES = {
    "path_traversal": "Mask path is unsafe.",
    "missing_file": "Mask file is missing.",
    "empty_file": "Mask file is empty.",
    "not_png": "Mask must be a PNG image.",
    "unreadable_image": "Mask file cannot be decoded.",
    "missing_alpha": "Mask must include alpha transparency.",
    "size_mismatch": "Mask size must match the user photo.",
    "empty_mask": "Mask has no editable transparent region.",
    "tiny_coverage": "Mask editable region is too small.",
    "full_image_mask": "Mask cannot edit the full image.",
    "excessive_coverage": "Mask editable region is too large.",
}


@dataclass
class MaskReadiness:
    ready: bool = False
    error_code: str | None = None
    error_message: str | None = None
    width: int | None = None
    height: int | None = None
    base_width: int | None = None
    base_height: int | None = None
    coverage_percent: float | None = None

    def mark_error(self, code: str) -> "MaskReadiness":
        self.ready = False
        self.error_code = code
        self.error_message = MASK_ERROR_MESSAGES.get(code, "Mask is not ready.")
        return self


@dataclass
class MaskResult:
    mask_image_url: str
    mask_path: Path
    readiness: MaskReadiness
    mode: str


def _safe_existing_upload_path(path: Path) -> Path:
    upload_root = get_settings().upload_dir.resolve()
    target = Path(path).resolve()
    if upload_root != target and upload_root not in target.parents:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mask path is unsafe.")
    if not target.exists() or not target.is_file():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mask file is missing.")
    return target


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in {"RGBA", "LA"} or "transparency" in image.info


def _load_base_size(base_image_path: Path) -> tuple[int, int]:
    try:
        with Image.open(_safe_existing_upload_path(base_image_path)) as base_image:
            return base_image.size
    except (OSError, SyntaxError, UnidentifiedImageError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo file is not readable.") from exc


def calculate_edit_coverage(mask_path: Path) -> float:
    """Return percent of transparent/editable pixels in an OpenAI edit mask."""

    with Image.open(mask_path) as image:
        mask_image = image.convert("RGBA")
        alpha = mask_image.getchannel("A")
        total_pixels = mask_image.width * mask_image.height
        if total_pixels <= 0:
            return 0.0
        editable_pixels = sum(alpha.histogram()[:EDITABLE_ALPHA_THRESHOLD])
        return editable_pixels / total_pixels * 100


def validate_edit_mask(mask_path: Path, base_image_path: Path) -> MaskReadiness:
    """Validate a PNG edit mask for one user photo without leaking server paths."""

    readiness = MaskReadiness()
    try:
        safe_mask_path = _safe_existing_upload_path(mask_path)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if "unsafe" in detail:
            return readiness.mark_error("path_traversal")
        return readiness.mark_error("missing_file")

    if safe_mask_path.stat().st_size <= 0:
        return readiness.mark_error("empty_file")
    if safe_mask_path.suffix.lower() != ".png":
        return readiness.mark_error("not_png")

    try:
        base_width, base_height = _load_base_size(base_image_path)
        with Image.open(safe_mask_path) as image:
            if image.format != "PNG":
                return readiness.mark_error("not_png")
            if not _has_alpha(image):
                return readiness.mark_error("missing_alpha")
            mask_image = image.convert("RGBA")
            readiness.width, readiness.height = mask_image.size
            readiness.base_width, readiness.base_height = base_width, base_height
    except HTTPException:
        raise
    except (OSError, SyntaxError, UnidentifiedImageError):
        return readiness.mark_error("unreadable_image")

    if (readiness.width, readiness.height) != (readiness.base_width, readiness.base_height):
        return readiness.mark_error("size_mismatch")

    try:
        readiness.coverage_percent = calculate_edit_coverage(safe_mask_path)
    except (OSError, SyntaxError, UnidentifiedImageError):
        return readiness.mark_error("unreadable_image")

    min_coverage = get_settings().user_photo_mask_min_coverage_percent
    max_coverage = get_settings().user_photo_mask_max_coverage_percent
    coverage = readiness.coverage_percent or 0.0
    if coverage <= 0:
        return readiness.mark_error("empty_mask")
    if coverage < min_coverage:
        return readiness.mark_error("tiny_coverage")
    if coverage >= 100:
        return readiness.mark_error("full_image_mask")
    if coverage > max_coverage:
        return readiness.mark_error("excessive_coverage")

    readiness.ready = True
    return readiness


def ensure_mask_matches_base(mask_path: Path, base_image_path: Path) -> None:
    """Raise a controlled error when a mask is not usable for the base image."""

    readiness = validate_edit_mask(mask_path, base_image_path)
    if not readiness.ready:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo mask is not valid for editing.")


def save_mask_image(mask_bytes: bytes) -> str:
    """Persist validated mask bytes as a normalized PNG and return a public upload URL."""

    if not mask_bytes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mask file is empty.")
    if len(mask_bytes) > get_settings().max_upload_size_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Mask file is too large.")
    try:
        with Image.open(BytesIO(mask_bytes)) as image:
            if image.format != "PNG":
                raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Mask must be a PNG image.")
            normalized = image.convert("RGBA")
    except HTTPException:
        raise
    except (OSError, SyntaxError, UnidentifiedImageError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Mask file cannot be decoded.") from exc

    target_dir = get_settings().upload_dir / MASK_FOLDER
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid4().hex}.png"
    target_path = target_dir / filename
    normalized.save(target_path, format="PNG")
    return f"/uploads/{MASK_FOLDER}/{filename}"


def _mock_mask_bytes(base_image_path: Path) -> bytes:
    width, height = _load_base_size(base_image_path)
    mask = Image.new("RGBA", (width, height), color=(0, 0, 0, 255))
    left = max(0, int(width * GENERATED_MASK_LEFT_RATIO))
    top = max(0, int(height * GENERATED_MASK_TOP_RATIO))
    right = min(width, int(width * GENERATED_MASK_RIGHT_RATIO))
    bottom = min(height, int(height * GENERATED_MASK_BOTTOM_RATIO))
    ImageDraw.Draw(mask).rectangle((left, top, right, bottom), fill=(0, 0, 0, 0))
    buffer = BytesIO()
    mask.save(buffer, format="PNG")
    return buffer.getvalue()


def _central_upper_garment_mask(base_image_path: Path) -> Image.Image:
    width, height = _load_base_size(base_image_path)
    if width < 160 or height < 160:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo is too small for preset mask editing.")

    mask = Image.new("RGBA", (width, height), color=(0, 0, 0, 255))
    draw = ImageDraw.Draw(mask)
    left = int(width * 0.32)
    right = int(width * 0.68)
    top = int(height * 0.38)
    bottom = int(height * 0.72)
    shoulder_inset = int(width * 0.04)
    lower_inset = int(width * 0.02)
    points = [
        (left + shoulder_inset, top),
        (right - shoulder_inset, top),
        (right, int(height * 0.50)),
        (right - lower_inset, bottom),
        (left + lower_inset, bottom),
        (left, int(height * 0.50)),
    ]
    draw.polygon(points, fill=(0, 0, 0, 0))
    return mask


def _visible_inner_tshirt_allowed_region(size: tuple[int, int]) -> Image.Image:
    """Return the narrow torso region in which the inner garment may be edited."""

    width, height = size
    allowed = Image.new("L", size, color=0)
    draw = ImageDraw.Draw(allowed)
    left = int(width * 0.30)
    right = int(width * 0.70)
    top = int(height * 0.34)
    bottom = int(height * 0.74)
    center_x = width / 2
    half_width = max(1, (right - left) / 2)

    for y in range(top, bottom):
        y_progress = (y - top) / max(1, bottom - top)
        # A narrow hourglass avoids arms and open overshirt panels.
        allowed_half_ratio = 0.42 + 0.26 * min(1.0, y_progress * 1.4)
        allowed_half_width = int(half_width * allowed_half_ratio)
        draw.line(
            (
                max(0, int(center_x) - allowed_half_width),
                y,
                min(width - 1, int(center_x) + allowed_half_width),
                y,
            ),
            fill=255,
        )
    return allowed


def _visible_inner_tshirt_light_allowed_region(size: tuple[int, int]) -> Image.Image:
    """Return a wider torso region for center-connected light garment pixels."""

    width, height = size
    allowed = Image.new("L", size, color=0)
    top = int(height * 0.16)
    bottom = int(height * 0.92)
    center_x = width * 0.48
    top_half_width = width * 0.20
    bottom_half_width = width * 0.27
    ImageDraw.Draw(allowed).polygon(
        [
            (int(center_x - top_half_width), top),
            (int(center_x + top_half_width), top),
            (int(center_x + bottom_half_width), bottom),
            (int(center_x - bottom_half_width), bottom),
        ],
        fill=255,
    )
    return allowed


def _editable_coverage_percent(alpha: Image.Image) -> float:
    total_pixels = alpha.width * alpha.height
    if total_pixels <= 0:
        return 0.0
    editable_pixels = sum(alpha.histogram()[:EDITABLE_ALPHA_THRESHOLD])
    return editable_pixels / total_pixels * 100


def _center_seed_editable_ratio(alpha: Image.Image) -> float:
    width, height = alpha.size
    seed_box = (
        int(width * ADAPTIVE_INNER_GARMENT_SEED_LEFT_RATIO),
        int(height * ADAPTIVE_INNER_GARMENT_SEED_TOP_RATIO),
        max(1, int(width * ADAPTIVE_INNER_GARMENT_SEED_RIGHT_RATIO)),
        max(1, int(height * ADAPTIVE_INNER_GARMENT_SEED_BOTTOM_RATIO)),
    )
    seed_alpha = alpha.crop(seed_box)
    total_pixels = seed_alpha.width * seed_alpha.height
    if total_pixels <= 0:
        return 0.0
    editable_pixels = sum(seed_alpha.histogram()[:EDITABLE_ALPHA_THRESHOLD])
    return editable_pixels / total_pixels


def _center_connected_light_alpha(candidate: Image.Image) -> Image.Image | None:
    """Convert the light candidate nearest the lower torso center into edit alpha."""

    width, height = candidate.size
    seed_left = int(width * LIGHT_INNER_GARMENT_SEED_LEFT_RATIO)
    seed_right = max(seed_left + 1, int(width * LIGHT_INNER_GARMENT_SEED_RIGHT_RATIO))
    seed_top = int(height * LIGHT_INNER_GARMENT_SEED_TOP_RATIO)
    seed_bottom = max(seed_top + 1, int(height * LIGHT_INNER_GARMENT_SEED_BOTTOM_RATIO))
    target_x = int(width * 0.46)
    target_y = int(height * 0.62)
    pixels = candidate.load()
    seed_points = (
        (x, y)
        for y in range(seed_top, min(height, seed_bottom))
        for x in range(seed_left, min(width, seed_right))
        if pixels[x, y] >= EDITABLE_ALPHA_THRESHOLD
    )
    seed_point = min(
        seed_points,
        key=lambda point: (point[0] - target_x) ** 2 + (point[1] - target_y) ** 2,
        default=None,
    )
    if seed_point is None:
        return None

    connected = candidate.copy()
    connected_fill = 128
    ImageDraw.floodfill(connected, seed_point, connected_fill)
    return connected.point(lambda value: 0 if value == connected_fill else 255, mode="L")


def _adaptive_visible_inner_tshirt_alpha(rgb: Image.Image, allowed: Image.Image) -> Image.Image | None:
    """Segment a center-connected colored inner garment without broadening the ROI."""

    width, height = rgb.size
    if min(width, height) < ADAPTIVE_INNER_GARMENT_MIN_DIMENSION:
        return None

    seed_left = int(width * ADAPTIVE_INNER_GARMENT_SEED_LEFT_RATIO)
    seed_right = max(seed_left + 1, int(width * ADAPTIVE_INNER_GARMENT_SEED_RIGHT_RATIO))
    seed_top = int(height * ADAPTIVE_INNER_GARMENT_SEED_TOP_RATIO)
    seed_bottom = max(seed_top + 1, int(height * ADAPTIVE_INNER_GARMENT_SEED_BOTTOM_RATIO))
    ycbcr = rgb.convert("YCbCr")
    ycbcr_pixels = ycbcr.load()
    allowed_pixels = allowed.load()
    seed_samples = [
        ycbcr_pixels[x, y]
        for y in range(seed_top, min(height, seed_bottom))
        for x in range(seed_left, min(width, seed_right))
        if allowed_pixels[x, y] >= EDITABLE_ALPHA_THRESHOLD
    ]
    if not seed_samples:
        return None

    seed_luma = int(median(sample[0] for sample in seed_samples))
    seed_cb = int(median(sample[1] for sample in seed_samples))
    seed_cr = int(median(sample[2] for sample in seed_samples))
    seed_chroma_strength = ((seed_cb - 128) ** 2 + (seed_cr - 128) ** 2) ** 0.5
    luma_deviation = median(abs(sample[0] - seed_luma) for sample in seed_samples)
    chroma_deviation = median(
        ((sample[1] - seed_cb) ** 2 + (sample[2] - seed_cr) ** 2) ** 0.5 for sample in seed_samples
    )
    if (
        luma_deviation > ADAPTIVE_INNER_GARMENT_MAX_SEED_LUMA_DEVIATION
        or chroma_deviation > ADAPTIVE_INNER_GARMENT_MAX_SEED_CHROMA_DEVIATION
        or (
            seed_luma < ADAPTIVE_INNER_GARMENT_DARK_NEUTRAL_LUMA
            and seed_chroma_strength < ADAPTIVE_INNER_GARMENT_DARK_NEUTRAL_CHROMA
        )
    ):
        return None

    candidate = Image.new("L", (width, height), color=0)
    candidate_pixels = candidate.load()
    allowed_bbox = allowed.getbbox()
    if allowed_bbox is None:
        return None
    left, top, right, bottom = allowed_bbox
    max_chroma_distance_squared = ADAPTIVE_INNER_GARMENT_MAX_CHROMA_DISTANCE**2
    for y in range(top, bottom):
        for x in range(left, right):
            if allowed_pixels[x, y] < EDITABLE_ALPHA_THRESHOLD:
                continue
            luma, cb, cr = ycbcr_pixels[x, y]
            if abs(luma - seed_luma) > ADAPTIVE_INNER_GARMENT_MAX_LUMA_DISTANCE:
                continue
            if (cb - seed_cb) ** 2 + (cr - seed_cr) ** 2 > max_chroma_distance_squared:
                continue
            candidate_pixels[x, y] = 255

    # Close only small texture/shadow gaps. Larger objects such as a phone remain protected.
    candidate = candidate.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    candidate = Image.composite(candidate, Image.new("L", (width, height), color=0), allowed)
    candidate_pixels = candidate.load()
    seed_point: tuple[int, int] | None = None
    for y in range(seed_top, min(height, seed_bottom)):
        for x in range(seed_left, min(width, seed_right)):
            if candidate_pixels[x, y] >= EDITABLE_ALPHA_THRESHOLD:
                seed_point = (x, y)
                break
        if seed_point is not None:
            break
    if seed_point is None:
        return None

    connected_fill = 128
    ImageDraw.floodfill(candidate, seed_point, connected_fill)
    alpha = candidate.point(lambda value: 0 if value == connected_fill else 255, mode="L")
    editable_pixels = sum(alpha.histogram()[:EDITABLE_ALPHA_THRESHOLD])
    allowed_pixels_count = sum(allowed.histogram()[EDITABLE_ALPHA_THRESHOLD:])
    allowed_fill_ratio = editable_pixels / allowed_pixels_count if allowed_pixels_count else 1.0
    if allowed_fill_ratio > ADAPTIVE_INNER_GARMENT_MAX_ALLOWED_FILL_RATIO:
        return None
    return alpha


def _visible_inner_tshirt_mask(base_image_path: Path) -> Image.Image:
    """Create a conservative mask for an inner T-shirt under an open overshirt.

    Light neutral garments use the original deterministic detector. A bounded
    center-connected color fallback supports darker or colored garments while
    keeping the overshirt, hands, phone, face, and background protected.
    Low-confidence photos still fail normal coverage validation.
    """

    try:
        with Image.open(_safe_existing_upload_path(base_image_path)) as image:
            rgb = image.convert("RGB")
    except (OSError, SyntaxError, UnidentifiedImageError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo file is not readable.") from exc

    width, height = rgb.size
    if width < 160 or height < 160:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo is too small for preset mask editing.")

    pixels = rgb.load()
    adaptive_allowed = _visible_inner_tshirt_allowed_region((width, height))
    light_allowed = (
        _visible_inner_tshirt_light_allowed_region((width, height))
        if min(width, height) >= ADAPTIVE_INNER_GARMENT_MIN_DIMENSION
        else adaptive_allowed
    )
    light_allowed_pixels = light_allowed.load()
    light_allowed_bbox = light_allowed.getbbox()
    if light_allowed_bbox is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Preset clothing mask is not valid for editing.")
    left, top, right, bottom = light_allowed_bbox

    light_candidate = Image.new("L", (width, height), color=0)
    light_candidate_pixels = light_candidate.load()
    for y in range(top, bottom):
        for x in range(left, right):
            if light_allowed_pixels[x, y] < EDITABLE_ALPHA_THRESHOLD:
                continue
            red, green, blue = pixels[x, y]
            brightness = (red + green + blue) / 3
            chroma = max(red, green, blue) - min(red, green, blue)
            # Target light/neutral fabric. This deliberately excludes saturated green/blue overshirts,
            # skin, dark phones, and most backgrounds.
            if brightness >= 138 and chroma <= 78 and red >= 120 and green >= 120 and blue >= 112:
                light_candidate_pixels[x, y] = 255

    # Close small texture/shadow gaps, then keep only the center-connected garment component.
    light_candidate = light_candidate.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
    light_candidate = Image.composite(
        light_candidate,
        Image.new("L", (width, height), color=0),
        light_allowed,
    )
    alpha = _center_connected_light_alpha(light_candidate)
    if alpha is None:
        alpha = Image.new("L", (width, height), color=255)

    primary_seed_ratio = _center_seed_editable_ratio(alpha)
    should_adapt = (
        _editable_coverage_percent(alpha) < get_settings().user_photo_mask_min_coverage_percent
        or primary_seed_ratio < ADAPTIVE_INNER_GARMENT_MIN_PRIMARY_SEED_EDITABLE_RATIO
    )
    adaptive_eligible = min(width, height) >= ADAPTIVE_INNER_GARMENT_MIN_DIMENSION
    if should_adapt and adaptive_eligible:
        adaptive_alpha = _adaptive_visible_inner_tshirt_alpha(rgb, adaptive_allowed)
        if adaptive_alpha is not None:
            alpha = adaptive_alpha
        elif primary_seed_ratio < ADAPTIVE_INNER_GARMENT_MIN_PRIMARY_SEED_EDITABLE_RATIO:
            alpha = Image.new("L", (width, height), color=255)

    mask = Image.new("RGBA", (width, height), color=(0, 0, 0, 255))
    mask.putalpha(alpha)
    return mask


def _preset_mask_bytes(base_image_path: Path, preset: str) -> bytes:
    if preset == MASK_PRESET_CENTRAL_UPPER_GARMENT:
        mask = _central_upper_garment_mask(base_image_path)
    elif preset in {MASK_PRESET_VISIBLE_INNER_TSHIRT, MASK_PRESET_OPEN_OVERSHIRT_INNER_GARMENT}:
        mask = _visible_inner_tshirt_mask(base_image_path)
    else:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, INVALID_MASK_PRESET_MESSAGE)

    buffer = BytesIO()
    mask.save(buffer, format="PNG")
    return buffer.getvalue()


def prepare_user_photo_preset_mask(base_image_path: Path, preset: str) -> MaskResult:
    """Create and validate a conservative explicit preset mask for one user photo."""

    normalized_preset = preset.strip().lower()
    if normalized_preset not in ALLOWED_MASK_PRESETS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, INVALID_MASK_PRESET_MESSAGE)

    mask_url = save_mask_image(_preset_mask_bytes(base_image_path, normalized_preset))
    mask_path = resolve_upload_path(mask_url)
    readiness = validate_edit_mask(mask_path, base_image_path)
    if not readiness.ready:
        try:
            mask_path.unlink()
        except OSError:
            pass
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Preset clothing mask is not valid for editing.")
    return MaskResult(mask_image_url=mask_url, mask_path=mask_path, readiness=readiness, mode=f"preset:{normalized_preset}")


def _mask_mode() -> str:
    mode = get_settings().user_photo_mask_mode.strip().lower()
    return mode if mode in ALLOWED_MASK_MODES else "off"


async def prepare_user_photo_mask(
    base_image_path: Path,
    provided_mask: UploadFile | None = None,
    *,
    allow_generated_mask: bool = False,
) -> MaskResult | None:
    """Prepare an optional edit mask according to USER_PHOTO_MASK_MODE."""

    mode = _mask_mode()
    settings = get_settings()
    if mode == "off":
        if provided_mask is not None:
            if (provided_mask.content_type or "").lower() != "image/png":
                raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Mask must be a PNG image.")
            mask_bytes = await provided_mask.read()
            mode = "provided"
        elif allow_generated_mask and settings.user_photo_require_mask_for_strict_edit and not settings.is_production_like:
            mask_bytes = _mock_mask_bytes(base_image_path)
            mode = "generated"
        else:
            if settings.user_photo_require_mask_for_strict_edit:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, STRICT_MASK_REQUIRED_MESSAGE)
            return None
    elif mode == "provider":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, MASK_PROVIDER_NOT_CONFIGURED_MESSAGE)
    elif mode == "provided":
        if provided_mask is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, STRICT_MASK_REQUIRED_MESSAGE)
        if (provided_mask.content_type or "").lower() != "image/png":
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Mask must be a PNG image.")
        mask_bytes = await provided_mask.read()
    else:
        if settings.is_production_like:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, STRICT_MASK_REQUIRED_MESSAGE)
        mask_bytes = _mock_mask_bytes(base_image_path)

    mask_url = save_mask_image(mask_bytes)
    mask_path = resolve_upload_path(mask_url)
    readiness = validate_edit_mask(mask_path, base_image_path)
    if not readiness.ready:
        try:
            mask_path.unlink()
        except OSError:
            pass
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "User photo mask is not valid for editing.")
    return MaskResult(mask_image_url=mask_url, mask_path=mask_path, readiness=readiness, mode=mode)
