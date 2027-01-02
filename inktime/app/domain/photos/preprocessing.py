from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import re
from numbers import Rational
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image, ImageStat

from inktime.app.domain.rendering.composition import (
    analyze_crop_focus,
)
from inktime.app.domain.rendering.composition import evaluate_e6_suitability
from inktime.app.domain.photos.dates import parse_photo_datetime

from inktime.app.domain.photos.formats import MAX_SOURCE_EDGE, MAX_SOURCE_PIXELS, bounded_rgb, safe_image_open


_DCT_COS = tuple(
    tuple(math.cos((2 * position + 1) * frequency * math.pi / 64) for position in range(32))
    for frequency in range(8)
)
_EXIF_JSON_MAX_BYTES = 64 * 1024
# Store capture and rendering metadata only. Do not copy arbitrary private
# tags, owner names, serials, embedded thumbnails or free-form comments.
_CAPTURE_TAGS = frozenset({
    "DateTimeOriginal", "DateTime", "DateTimeDigitized", "Orientation", "Software",
    "OffsetTime", "OffsetTimeOriginal", "OffsetTimeDigitized", "SubsecTime",
    "SubsecTimeOriginal", "SubSecTime", "SubSecTimeOriginal", "Make", "Model",
    "LensMake", "LensModel", "FNumber", "ExposureTime", "FocalLength", "Flash",
    "FocalLengthIn35mmFilm", "ISOSpeedRatings", "PhotographicSensitivity", "ISOSpeed",
    "ExposureProgram", "ExposureMode", "ExposureBiasValue", "MeteringMode",
    "WhiteBalance", "ColorSpace", "ApertureValue", "ShutterSpeedValue",
    "ExifImageWidth", "ExifImageHeight", "ImageWidth", "ImageLength",
})


@dataclass(frozen=True)
class LocalPhotoFeatures:
    sha256: str
    perceptual_hash: str | None
    difference_hash: str | None
    width: int
    height: int
    format: str
    orientation: int
    camera_make: str | None
    camera_model: str | None
    lens_model: str | None
    exif_json: str | None
    captured_at: str | None
    gps_lat: float | None
    gps_lon: float | None
    brightness: float | None
    contrast: float | None
    blur_score: float | None
    overexposed_ratio: float | None
    underexposed_ratio: float | None
    screenshot_likelihood: float | None
    crop_focus_x: float | None
    crop_focus_y: float | None
    crop_subject_left: float | None
    crop_subject_top: float | None
    crop_subject_right: float | None
    crop_subject_bottom: float | None
    crop_method: str | None
    crop_face_count: int | None
    e6_score: float | None
    e6_contrast_score: float | None
    e6_subject_score: float | None
    e6_skin_score: float | None
    e6_text_score: float | None
    e6_skin_pixels: int | None
    capture_date_status: str = "missing"
    metadata_complete: bool = True
    local_features_complete: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


def _bits_to_hex(bits: list[bool]) -> str:
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return f"{value:0{len(bits) // 4}x}"


def _dhash(image: Image.Image) -> str:
    sample = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(sample.tobytes())
    bits = [pixels[y * 9 + x] > pixels[y * 9 + x + 1] for y in range(8) for x in range(8)]
    return _bits_to_hex(bits)


def _phash(image: Image.Image) -> str:
    sample = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = [float(value) for value in sample.tobytes()]
    coefficients: list[float] = []
    # 以可分離 DCT 取代每個係數重算 32×32 次三角函數；結果等價但 CPU 工作量更低。
    x_projection = [
        [sum(pixels[y * 32 + x] * _DCT_COS[u][x] for x in range(32)) for y in range(32)] for u in range(8)
    ]
    for u in range(8):
        for v in range(8):
            coefficients.append(sum(x_projection[u][y] * _DCT_COS[v][y] for y in range(32)))
    median = sorted(coefficients[1:])[len(coefficients[1:]) // 2]
    return _bits_to_hex([value > median for value in coefficients])


def _blur_variance(image: Image.Image) -> float:
    sample = image if image.mode == "L" else image.convert("L")
    sample.thumbnail((256, 256))
    width, height = sample.size
    if width < 3 or height < 3:
        return 0.0
    pixels: Any = sample.load()
    count = 0
    mean = 0.0
    squared_delta = 0.0
    for y in range(1, height - 1):
        for x in range(1, width - 1):
            value = (
                4 * pixels[x, y] - pixels[x - 1, y] - pixels[x + 1, y] - pixels[x, y - 1] - pixels[x, y + 1]
            )
            count += 1
            delta = value - mean
            mean += delta / count
            squared_delta += delta * (value - mean)
    return squared_delta / count if count else 0.0


def _gps_coordinate(values, reference, *, latitude: bool) -> float | None:

    try:
        if isinstance(reference, bytes):
            reference = reference.decode("ascii")
        axes = ("N", "S") if latitude else ("E", "W")
        if reference not in axes or not isinstance(values, (tuple, list)) or len(values) != 3:
            return None
        degrees, minutes, seconds = (float(value) for value in values)
        if not all(math.isfinite(value) for value in (degrees, minutes, seconds)):
            return None
        if degrees < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
            return None
        result = degrees + minutes / 60 + seconds / 3600
        if result > (90 if latitude else 180):
            return None
        return -result if reference == axes[1] else result
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        return None


def _safe_exif_json(values: dict[str, Any]) -> str:
    """Bound EXIF before it reaches SQLite; binary values are never persisted."""
    safe: dict[str, Any] = {}
    for key in sorted(_CAPTURE_TAGS.intersection(values)):
        value = values[key]
        if isinstance(value, str):
            safe[key] = value[:4096]
        elif isinstance(value, (int, float)) or isinstance(value, Rational):
            safe[key] = str(value)[:4096]
        else:
            continue
    if values.get("gps") == "[已擷取；診斷包會遮蔽精確座標]":
        safe["gps"] = values["gps"]
    while safe:
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= _EXIF_JSON_MAX_BYTES:
            return encoded
        safe.popitem()
    return "{}"


def exif_for_display(raw: object) -> str:
    """Apply the same allowlist to old EXIF without rewriting photo history."""
    if not isinstance(raw, str) or not raw or len(raw) > 4 * _EXIF_JSON_MAX_BYTES:
        return "{}"
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        return "{}"
    return _safe_exif_json(values) if isinstance(values, dict) else "{}"


def _capture_time(tags: dict[str, Any]) -> tuple[str | None, str]:
    """Keep each timestamp with its own fraction and offset, in local wall time."""
    status = "missing"
    for suffix in ("Original", ""):
        raw = tags.get("DateTime" + suffix)
        if not raw:
            continue
        parsed_captured = parse_photo_datetime(str(raw))
        if parsed_captured is None:
            status = "invalid"
            continue
        fraction = str(tags.get("SubsecTime" + suffix)
                       or tags.get("SubSecTime" + suffix) or "").strip()
        if re.fullmatch(r"[0-9]+", fraction):
            parsed_captured = parsed_captured.replace(microsecond=int(fraction[:6].ljust(6, "0")))
        captured_at = parsed_captured.isoformat()
        offset = str(tags.get("OffsetTime" + suffix) or "").strip()
        if parsed_captured.tzinfo is None and re.fullmatch(r"[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00", offset):
            captured_at += offset
        return captured_at, "valid"
    return None, status


class PhotoPreprocessor:
    def analyze(
        self,
        path: Path,
        *,
        include_metadata: bool = True,
        include_local_features: bool = True,
        max_pixels: int = MAX_SOURCE_PIXELS,
        max_edge: int = MAX_SOURCE_EDGE,
    ) -> LocalPhotoFeatures:
        """一次讀檔，可依掃描模式只做 Metadata 或本地影像特徵。

        SHA-256、格式與尺寸永遠取得，因為它們是搬移／重複辨識與內容變更
        失效判斷的最低安全資料。
        """
        with safe_image_open(path, hash_source=True, max_pixels=max_pixels, max_edge=max_edge) as opened:
            content_hash = str(opened.info["inktime_source_sha256"])
            original_format = opened.format or path.suffix.lstrip(".").upper()
            original_width, original_height = opened.size
            exif = opened.getexif()
            exif_named = {
                ExifTags.TAGS[key]: exif[key] for key in exif if ExifTags.TAGS.get(key) in _CAPTURE_TAGS
            }
            try:
                exif_detail = exif.get_ifd(34665)
            except (AttributeError, KeyError, TypeError):
                exif_detail = {}
            for key, value in exif_detail.items():
                tag = ExifTags.TAGS.get(key)
                if tag in _CAPTURE_TAGS:
                    exif_named.setdefault(tag, value)
            gps_raw = exif.get_ifd(34853) if include_metadata and exif and 34853 in exif else {}
            gps = {ExifTags.GPSTAGS.get(key, str(key)): value for key, value in gps_raw.items()}
            lat = (
                _gps_coordinate(gps.get("GPSLatitude"), gps.get("GPSLatitudeRef"), latitude=True)
                if include_metadata
                else None
            )
            lon = (
                _gps_coordinate(gps.get("GPSLongitude"), gps.get("GPSLongitudeRef"), latitude=False)
                if include_metadata
                else None
            )
            if lat is None or lon is None:
                lat = lon = None
            captured_at, capture_date_status = _capture_time(exif_named) if include_metadata else (None, "missing")
            try:
                orientation = int(opened.info.get("original_orientation") or exif.get(274, 1) or 1)
            except (ValueError, TypeError, OverflowError):
                orientation = 1
            if orientation not in range(1, 9):
                orientation = 1

            def camera_label(key: str) -> str | None:
                value = exif_named.get(key)
                return (value[:256].strip() or None) if isinstance(value, str) else None

            camera_make = camera_label("Make")
            camera_model = camera_label("Model")
            lens_model = camera_label("LensModel")
            width, height = (
                (original_height, original_width)
                if orientation in {5, 6, 7, 8} and original_format not in {"TIFF", "HEIF"}
                else (original_width, original_height)
            )
            serializable_exif = dict(exif_named) if include_metadata else None
            if serializable_exif is not None and lat is not None and lon is not None:
                serializable_exif["gps"] = "[已擷取；診斷包會遮蔽精確座標]"

            perceptual_hash = difference_hash = None
            brightness = contrast = blur_score = None
            overexposed_ratio = underexposed_ratio = screenshot_likelihood = None
            crop_focus_x = crop_focus_y = None
            crop_subject_left = crop_subject_top = None
            crop_subject_right = crop_subject_bottom = None
            crop_method = None
            crop_face_count = None
            e6_metrics = None
            if include_local_features:
                image = bounded_rgb(opened, 512)
                grayscale = image.convert("L")
                crop = analyze_crop_focus(image)
                stat = ImageStat.Stat(grayscale)
                histogram = grayscale.histogram()
                total_pixels = max(1, grayscale.width * grayscale.height)
                common_screen_sizes = {
                    (750, 1334),
                    (828, 1792),
                    (1080, 1920),
                    (1080, 2340),
                    (1125, 2436),
                    (1170, 2532),
                    (1179, 2556),
                    (1242, 2688),
                    (1284, 2778),
                    (1290, 2796),
                    (1440, 2560),
                    (1920, 1080),
                    (2048, 2732),
                }
                normalized_size = (min(width, height), max(width, height))
                normalized_screen_sizes = {
                    (min(screen_width, screen_height), max(screen_width, screen_height))
                    for screen_width, screen_height in common_screen_sizes
                }
                exact_screen_size = normalized_size in normalized_screen_sizes
                ratio = min(width, height) / max(width, height) if width and height else 0
                screen_ratios = {
                    min(screen_width, screen_height) / max(screen_width, screen_height)
                    for screen_width, screen_height in common_screen_sizes
                }
                screen_ratio = any(abs(ratio - candidate) < 0.004 for candidate in screen_ratios)
                filename = path.name.casefold()
                software = str(exif_named.get("Software", "")).casefold()
                screenshot_markers = (
                    "screenshot",
                    "screen shot",
                    "screen capture",
                    "螢幕快照",
                    "螢幕擷取",
                    "截圖",
                    "截屏",
                    "スクリーンショット",
                    "화면 캡처",
                )
                filename_match = any(marker in filename for marker in screenshot_markers)
                software_match = any(marker in software for marker in screenshot_markers)
                perceptual_hash = _phash(image)
                difference_hash = _dhash(image)
                brightness = float(stat.mean[0])
                contrast = float(stat.stddev[0])
                blur_score = float(_blur_variance(grayscale))
                overexposed_ratio = sum(histogram[245:]) / total_pixels
                underexposed_ratio = sum(histogram[:11]) / total_pixels
                screenshot_likelihood = min(
                    1.0,
                    # Screen dimensions, missing EXIF and PNG are useful
                    # corroborating evidence, not proof by themselves.  This
                    # keeps ordinary 1080x1920 PNG exports out of auto-exclude.
                    (0.95 if filename_match else 0)
                    + (0.90 if software_match else 0)
                    + (0.08 if exact_screen_size else 0)
                    + (0.04 if screen_ratio and not exact_screen_size else 0)
                    + (0.08 if not exif_named.get("Make") else 0)
                    + (0.04 if original_format.upper() == "PNG" else 0),
                )
                crop_focus_x = crop.focus_x
                crop_focus_y = crop.focus_y
                crop_subject_left = crop.subject_left
                crop_subject_top = crop.subject_top
                crop_subject_right = crop.subject_right
                crop_subject_bottom = crop.subject_bottom
                crop_method = crop.method
                crop_face_count = crop.face_count
                # Reuse the already decoded/oriented image and bound the E6
                # calculation to the same 512px working sample.
                e6_sample = image.copy()
                e6_sample.thumbnail((512, 512), Image.Resampling.LANCZOS)
                e6_metrics = evaluate_e6_suitability(e6_sample.convert("RGB"))
            return LocalPhotoFeatures(
                sha256=content_hash,
                perceptual_hash=perceptual_hash,
                difference_hash=difference_hash,
                width=width,
                height=height,
                format=original_format,
                orientation=orientation,
                camera_make=camera_make,
                camera_model=camera_model,
                lens_model=lens_model,
                exif_json=_safe_exif_json(serializable_exif) if serializable_exif is not None else None,
                captured_at=captured_at,
                gps_lat=lat,
                gps_lon=lon,
                brightness=brightness,
                contrast=contrast,
                blur_score=blur_score,
                overexposed_ratio=overexposed_ratio,
                underexposed_ratio=underexposed_ratio,
                screenshot_likelihood=screenshot_likelihood,
                crop_focus_x=crop_focus_x,
                crop_focus_y=crop_focus_y,
                crop_subject_left=crop_subject_left,
                crop_subject_top=crop_subject_top,
                crop_subject_right=crop_subject_right,
                crop_subject_bottom=crop_subject_bottom,
                crop_method=crop_method,
                crop_face_count=crop_face_count,
                e6_score=e6_metrics.score if e6_metrics is not None else None,
                e6_contrast_score=e6_metrics.contrast_score if e6_metrics is not None else None,
                e6_subject_score=e6_metrics.subject_score if e6_metrics is not None else None,
                e6_skin_score=e6_metrics.skin_score if e6_metrics is not None else None,
                e6_text_score=e6_metrics.text_score if e6_metrics is not None else None,
                e6_skin_pixels=e6_metrics.skin_pixels if e6_metrics is not None else None,
                capture_date_status=capture_date_status,
                metadata_complete=include_metadata,
                local_features_complete=include_local_features,
            )
