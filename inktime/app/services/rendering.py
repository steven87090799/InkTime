# ruff: noqa: S608  # SQL fragments below are built only from server-controlled predicates.
from __future__ import annotations

from inktime.app.domain.rendering.palette import quantization_parameters

from contextlib import contextmanager
from contextvars import ContextVar

import calendar
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import random
import re
import time
import unicodedata
from typing import Any, cast

from inktime.app.core.json_values import json_bool, json_int
from inktime.app.core.logging import log_event, should_log_rate_limited

from PIL import Image, ImageDraw, ImageFont, ImageOps

from inktime.app.core.paths import safe_join
from inktime.app.domain.photos.formats import ImageSourceError, assert_source_content, load_rgb
from inktime.app.db import Database
from inktime.app.domain.photos import LocationResolver, parse_photo_date
from inktime.app.domain.photos.places import place_date_label
from inktime.app.domain.photos.rotation import exposure_count, last_exposure_at
from inktime.app.domain.analysis.schema import DEFAULT_SIDE_CAPTION_MAX_CHARS
from inktime.app.repositories.photo_locations import PhotoLocationRepository
from inktime.app.domain.rendering import (
    AtomicReleasePublisher,
    DISPLAY_PROFILES,
    FontManager,
    Rect,
    analyze_crop_focus,
    calculate_epaper_contrast_risk,
    current_local_date,
    evaluate_e6_suitability,
    fit_with_focus,
    build_local_caption,
    resolve_adaptive_pair_geometry,
    resolve_layout_geometry,
)
from inktime.app.domain.analysis.execution_mode import execution_mode
from inktime.app.domain.rendering.content_mode import content_mode
from inktime.app.domain.analysis.seasonal import seasonal_month_days
from inktime.app.domain.analysis.scoring import (
    LOCAL_QUALITY_SCORE_KIND,
    SEMANTIC_SCORE_KIND,
    preferred_analysis_order_sql,
)
from inktime.app.services.virtual_preview import VirtualPreviewStore
from inktime.app.services.local_selection import LocalSelectionPolicy
from inktime.app.domain.rendering.system_presets import DEFAULT_RENDER_DITHER, DEFAULT_RENDER_PROFILE
from inktime.app.domain.photos.orientation import (
    EffectiveOrientation,
    original_exif_orientation,
    resolve_effective_orientation,
)
from inktime.app.domain.rendering.adaptive_layout import (
    InsufficientPhotoContentError,
    auto_photo_layout,
    pair_orientation,
    pair_score,
    photo_orientation,
    select_auto_photo_frames,
    select_pair_candidate,
)
from inktime.app.domain.rendering.layout_geometry import (
    LayoutGeometry,
    resolve_compact_pair_geometry,
    with_photo_date_footers,
)
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.repositories.display_history import DisplayHistoryRepository
from inktime.app.repositories.render_candidates import RenderCandidateRepository
from inktime.app.repositories.settings import SettingsRepository
from inktime.app.services.weather import WeatherService
from inktime.app.services.release_coordinator import ReleaseCoordinator
from inktime.app.services.render_cache import RENDERER_VERSION


LAYOUTS = {
    "full": "單張照片",
    "auto_photo": "自動照片（橫單直雙；雙圖左側短句）",
    "postcard": "明信片",
    "photo_info": "照片＋日期地點",
    "photo_pair": "雙照片拼版・一句話與日期",
    "photo_pair_caption": "雙照片・各自一句話與日期",
    "adaptive_memory": "智慧自適應回憶",
    "calendar": "月曆相框",
    "weather_sensor": "天氣＋室內溫溼度",
}
FRAME_ORIENTATIONS = {"portrait": "直向", "landscape": "橫向"}
FIT_MODES = {
    "stretch_fill": "填滿照片區（不裁切，可微變形）",
    "contain": "完整顯示",
    "cover": "填滿並裁切",
}
PORTRAIT_ONLY_LAYOUTS = {"calendar", "weather_sensor"}
LOGGER = logging.getLogger("render")


def _caption_units(text: str) -> list[str]:
    units: list[str] = []
    for char in text:
        if units and (unicodedata.category(char).startswith("M") or char == "\u200d"
                      or units[-1].endswith("\u200d") or 0x1F3FB <= ord(char) <= 0x1F3FF):
            units[-1] += char
        else:
            units.append(char)
    return units


def _fit_caption_line(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    suffix = "..."
    if draw.textlength(suffix, font=font) > width:
        return ""
    units = _caption_units(text)
    while units and draw.textlength("".join(units) + suffix, font=font) > width:
        units.pop()
    return "".join(units).rstrip() + suffix


def _required_rect(rect: Rect | None, slot: str) -> Rect:
    if rect is None:
        raise ValueError(f"RENDER-005 版型缺少必要區域：{slot}")
    return rect


def _postcard_caption_bounds(info_rect: Rect) -> tuple[int, int, int, int]:
    """Keep the historical postcard caption baseline inside its footer."""
    return info_rect.x + 4, info_rect.y + 16, info_rect.bottom - 48, info_rect.width - 8


def _calendar_metadata_origin(caption_rect: Rect) -> tuple[int, int]:
    """Return the historical calendar metadata anchor."""
    return caption_rect.x, caption_rect.y


def _weather_metadata_origin(caption_rect: Rect) -> tuple[int, int]:
    """Return the historical weather metadata anchor."""
    return caption_rect.x, caption_rect.y


def draw_caption_footer(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    font_path: Path,
    x: int,
    top: int,
    bottom: int,
    width: int,
    fill: str = "black",
    wrap_enabled: bool = False,
    maximum_lines: int = 2,
    minimum_font_size: int = 17,
) -> tuple[int, int] | None:
    """Draw a short caption using the same server renderer text contract."""
    body = ImageFont.truetype(str(font_path), 24)
    if not wrap_enabled:
        draw.text((x, top), _fit_caption_line(draw, text, body, width), font=body, fill=fill)
        return None
    maximum = min(2, int(maximum_lines))
    minimum = int(minimum_font_size)
    fallback = None
    for size in range(24, minimum - 1, -1):
        font = ImageFont.truetype(str(font_path), size)
        line_height = draw.textbbox((0, 0), "國", font=font)[3] + 2
        capacity = min(maximum, (bottom - top) // line_height)
        lines: list[str] = []
        remaining = text.strip()
        while remaining and len(lines) < capacity:
            line = ""
            for char in _caption_units(remaining):
                if draw.textlength(line + char, font=font) > width:
                    word = re.search(r"[a-zA-Z0-9]+$", line)
                    if word and word.start() and char.isascii() and char.isalnum():
                        line = line[:word.start()]
                    break
                line += char
            if not line:
                break
            lines.append(line)
            remaining = remaining[len(line) :]
        if remaining and lines:
            lines[-1] = _fit_caption_line(draw, lines[-1] + remaining, font, width)
            if fallback is None or len("".join(lines)) > len("".join(fallback[0])):
                fallback = (lines, size, font)
            continue
        if lines:
            draw.multiline_text((x, top), "\n".join(lines), font=font, fill=fill, spacing=2)
            return len(lines), size
    if fallback:
        lines, size, font = fallback
        draw.multiline_text((x, top), "\n".join(lines), font=font, fill=fill, spacing=2)
        return len(lines), size
    draw.text((x, top), _fit_caption_line(draw, text, body, width), font=body, fill=fill)
    return None


class RenderService:
    def __init__(
        self,
        database: Database,
        photos: PhotoRepository,
        settings: SettingsRepository,
        fonts: FontManager,
        publisher: AtomicReleasePublisher,
        candidates: RenderCandidateRepository,
        release_coordinator: ReleaseCoordinator,
        locations: LocationResolver | None = None,
        weather: WeatherService | None = None,
        observability=None,
        resilience=None,
    ) -> None:
        self.database = database
        self.photos = photos
        self.settings = settings
        self.fonts = fonts
        self.publisher = publisher
        self.candidates = candidates
        self.release_coordinator = release_coordinator
        self.locations = locations
        self.weather = weather
        self._selection_devices: ContextVar[tuple[str, ...]] = ContextVar("selection_devices", default=())
        self.observability = observability
        self.resilience = resilience

    def _activity(self, event: str, message: str, **fields) -> None:
        if self.observability is not None:
            self.observability.record("DEBUG", "renderer", event, message, **fields)

    def resolve_effective_dither(
        self, primary, secondary=None, *, requested: str | None = None, device_config: dict | None = None
    ) -> dict[str, Any]:
        """One dither decision for preview fingerprints and release payloads."""
        device_config = device_config or {}
        photos = primary if isinstance(primary, (list, tuple)) else [primary, secondary]
        risks = [calculate_epaper_contrast_risk(photo) for photo in photos if photo is not None]
        primary_risk = risks[0] if risks else "low"
        secondary_risk = risks[1] if len(risks) > 1 else None
        device_override = device_config.get("dither")
        if requested:
            effective, source = requested, "request_override"
        elif device_override:
            effective, source = str(device_override), "device_override"
        elif bool(self.settings.get("render.auto_photo_smooth_enabled", False)) and "high" in risks:
            effective, source = "photo_smooth", "auto_photo_smooth"
        else:
            effective, source = str(self.settings.get("render.dither", DEFAULT_RENDER_DITHER)), "global"
        return {
            "requested_dither": requested,
            "effective_dither": effective,
            "override_source": source,
            "auto_photo_smooth_enabled": bool(self.settings.get("render.auto_photo_smooth_enabled", False)),
            "epaper_contrast_risk": "high" if "high" in risks else "medium" if "medium" in risks else "low",
            "primary_photo_risk": primary_risk,
            "secondary_photo_risk": secondary_risk,
            "photo_risks": [
                {"photo_id": str(photo["id"]), "risk": calculate_epaper_contrast_risk(photo)}
                for photo in photos
                if photo is not None
            ],
            "epaper_contrast_risk_rule_version": "epaper-contrast-risk-v1",
        }

    def _plan_dimensions(self, row, *, metadata_only: bool):
        data = dict(row)
        size = (int(data.get("width") or 0), int(data.get("height") or 0))
        if min(size) > 0 and len(str(data.get("sha256") or "")) == 64:
            return size[::-1] if self._orientation_for(data).rotation_degrees in (90, 270) else size
        if metadata_only:
            raise PreviewNeedsDecode()
        path = safe_join(Path(row["root_path"]), str(row["relative_path"]), decode_url=False)
        source, _ = self._load_oriented_photo(row, path, target_size=(512, 512))
        with source:
            return source.size

    def resolve_render_plan(
        self,
        photo_id: str,
        *,
        layout: str | None = None,
        crop_x: float | None = None,
        crop_y: float | None = None,
        secondary_photo_id: str | None = None,
        orientation: str | None = None,
        fit_mode: str | None = None,
        profile: str | None = None,
        dither: str | None = None,
        primary_caption: dict[str, Any] | None = None,
        secondary_caption: dict[str, Any] | None = None,
        device_config: dict[str, Any] | None = None,
        selection_target_date: date | None = None,
        display_date: date | None = None,
        metadata_only: bool = False,
    ) -> dict[str, Any]:
        """Resolve every data-dependent render choice before fingerprinting."""
        primary = self.photos.get_with_path(photo_id)
        if primary is None:
            raise KeyError(photo_id)
        device = device_config or {}
        layout_key = layout or str(
            device.get("layout_mode") or self.settings.get("render.layout", "auto_photo")
        )
        adaptive_requested = layout_key == "adaptive_memory"
        auto_photo_requested = layout_key == "auto_photo" or bool(device.get("_auto_photo", False))
        orientation_key = orientation or str(
            device.get("frame_orientation") or self.settings.get("render.frame_orientation", "landscape")
        )
        effective_orientation = "portrait" if layout_key in PORTRAIT_ONLY_LAYOUTS else orientation_key
        fit_key = fit_mode or str(
            device.get("fit_mode") or self.settings.get("render.fit_mode", "cover")
        )
        if (
            layout_key not in LAYOUTS
            or effective_orientation not in FRAME_ORIENTATIONS
            or fit_key not in FIT_MODES
        ):
            raise ValueError("RENDER-005 無法建立有效的 Render Plan")
        if adaptive_requested:
            fit_key = "contain"
        elif auto_photo_requested and fit_key == "stretch_fill":
            fit_key = "cover"
        secondary_id = secondary_photo_id
        primary_source_size: tuple[int, int] | None = None
        if layout_key in {"photo_pair", "photo_pair_caption"} and (not secondary_id or secondary_id == photo_id):
            layout_key = "photo_info"
            secondary_id = None
            effective_orientation = "portrait" if layout_key in PORTRAIT_ONLY_LAYOUTS else orientation_key
        elif layout_key not in {"photo_pair", "photo_pair_caption", "adaptive_memory", "auto_photo"}:
            secondary_id = None
        if auto_photo_requested:
            if secondary_id and metadata_only:
                other = self.photos.get_with_path(secondary_id)
                if other is None:
                    raise KeyError(secondary_id)
                if all(int(row[key] or 0) > 0 for row in (primary, other) for key in ("width", "height")):
                    def planned_size(row):
                        size = (int(row["width"]), int(row["height"]))
                        return size[::-1] if self._orientation_for(dict(row)).rotation_degrees in (90, 270) else size
                    if (auto_photo_layout(planned_size(primary), effective_orientation) != "full"
                            and photo_orientation(planned_size(other)) != pair_orientation(effective_orientation)):
                        raise ValueError("RENDER-005 第二張照片方向不符")
            primary_source_size = self._plan_dimensions(primary, metadata_only=metadata_only)
            resolved_layout = auto_photo_layout(primary_source_size, effective_orientation)
            if device.get("_auto_photo") and layout_key != resolved_layout:
                raise ValueError("RENDER-005 照片方向已改變，必須重新準備自動版型")
            layout_key = resolved_layout
            if layout_key == "full":
                secondary_id = None
            elif secondary_id is None:
                candidate = self._select_auto_photo_pair_candidate(
                    dict(primary), frame_orientation=effective_orientation, target_date=selection_target_date,
                )
                if candidate is None:
                    raise InsufficientPhotoContentError("RENDER-005 自動照片需要另一張方向相符的照片")
                secondary_id = str(candidate["id"])
        if layout_key == "adaptive_memory":
            source_orientation = photo_orientation(self._plan_dimensions(primary, metadata_only=metadata_only))
            if source_orientation in {"square", effective_orientation}:
                layout_key = "photo_info"
                secondary_id = None
            elif secondary_id is None:
                with self._device_selection_scope([device["id"]] if device.get("id") else None):
                    candidate = self._select_adaptive_pair_candidate(
                        dict(primary), frame_orientation=effective_orientation, target_date=selection_target_date,
                    )
                if candidate is None:
                    layout_key = "photo_info"
                else:
                    secondary_id = str(candidate["id"])
        secondary = self.photos.get_with_path(secondary_id) if secondary_id else None
        if secondary_id and secondary is None:
            raise KeyError(secondary_id)
        if (layout_key == "adaptive_memory" or auto_photo_requested) and secondary is not None:
            production_secondary = (
                self.candidates.require_for_execution_mode(
                    [str(secondary["id"])], execution_mode(self.settings),
                    content_mode=content_mode(self.settings),
                )[0]
                if auto_photo_requested
                else (self.candidates.get_local(str(secondary["id"]))
                      if content_mode(self.settings) == "photo_only" else self.candidates.get(str(secondary["id"])))
            )
            desired = pair_orientation(effective_orientation)
            if production_secondary is None or pair_score(
                dict(primary), production_secondary, desired_orientation=desired
            ) is None:
                raise ValueError("RENDER-005 自動配對的第二張照片不符合安全方向契約")
            secondary = production_secondary
        dither_plan = self.resolve_effective_dither(
            primary, secondary, requested=dither, device_config=device
        )
        display_date = display_date or self._today()
        caption_records = self._caption_records(
            [photo for photo in (primary, secondary) if photo is not None], display_date
        )
        primary_caption = self._bound_caption_record(
            primary_caption or caption_records[str(primary["id"])], str(primary["id"])
        )
        resolved_secondary_caption = (
            self._bound_caption_record(
                secondary_caption or caption_records[str(secondary["id"])], str(secondary["id"])
            )
            if secondary is not None
            else None
        )
        if auto_photo_requested:
            primary_caption = self._compact_photo_caption(primary_caption)
            if resolved_secondary_caption is not None:
                resolved_secondary_caption = self._compact_photo_caption(resolved_secondary_caption)
        geometry = (
            resolve_adaptive_pair_geometry(
                effective_orientation,
                800 if effective_orientation == "landscape" else 480,
                480 if effective_orientation == "landscape" else 800,
            )
            if layout_key == "adaptive_memory" and secondary is not None
            else resolve_layout_geometry(
                layout_key,
                effective_orientation,
                800 if effective_orientation == "landscape" else 480,
                480 if effective_orientation == "landscape" else 800,
            )
        )
        capture_date_labels: dict[str, str] | None = None
        photo_footer_lines: dict[str, str] | None = None
        photo_footer_parts: dict[str, dict[str, str]] | None = None
        auto_pair_source_sizes: list[list[int]] | None = None
        if auto_photo_requested:
            geometry = with_photo_date_footers(geometry)
            if layout_key == "photo_pair" and effective_orientation == "landscape" and secondary is not None:
                assert primary_source_size is not None
                sizes = (primary_source_size, self._plan_dimensions(secondary, metadata_only=metadata_only))
                geometry = resolve_compact_pair_geometry(sizes)
                auto_pair_source_sizes = [list(size) for size in sizes]
                fit_key = "cover"
            capture_date_labels = {
                str(photo["id"]): self._date_label(self._captured_date(photo["captured_at"]))
                if bool(self.settings.get("render.show_capture_date", True)) else ""
                for photo in (primary, secondary) if photo is not None
            }
            location_labels = {
                str(photo["id"]): self.location_name(photo)
                for photo in (primary, secondary) if photo is not None
            }
            photo_footer_lines = {
                str(record["photo_id"]): " · ".join(
                    part for part in (
                        place_date_label(location_labels[str(record["photo_id"])],
                                         capture_date_labels[str(record["photo_id"])]),
                        " ".join(str(record.get("text") or "").split()),
                    ) if part
                )
                for record in (primary_caption, resolved_secondary_caption) if record is not None
            }
            photo_footer_parts = {
                str(record["photo_id"]): {
                    "caption": " ".join(str(record.get("text") or "").split()),
                    "date": capture_date_labels[str(record["photo_id"])],
                    "location": location_labels[str(record["photo_id"])],
                }
                for record in (primary_caption, resolved_secondary_caption) if record is not None
            }
        pair_caption_region = (
            "card_left" if auto_pair_source_sizes is not None
            or (layout_key == "adaptive_memory" and effective_orientation == "landscape")
            else "card_footer"
        )
        caption_ratios = [0.20, 0.20]
        if auto_pair_source_sizes is not None:
            caption_ratios = [
                caption.width / (photo.right - caption.x)
                for photo, caption in zip(geometry.photo_rects, geometry.caption_rects, strict=True)
            ]
        return {
            "version": "render-plan-v1",
            "layout": layout_key,
            "calendar_display_date": display_date.isoformat() if layout_key == "calendar" else None,
            "primary_photo_id": str(primary["id"]),
            "primary_sha256": str(primary["sha256"] or ""),
            "secondary_photo_id": str(secondary["id"]) if secondary is not None else None,
            "secondary_sha256": str(secondary["sha256"] or "") if secondary is not None else None,
            "fit_mode": fit_key,
            "manual_crop": [None, None] if auto_pair_source_sizes is not None else [
                crop_x if crop_x is not None else primary["crop_manual_x"],
                crop_y if crop_y is not None else primary["crop_manual_y"],
            ],
            "subject_box": [] if auto_pair_source_sizes is not None else list(self._subject_box(primary) or ()),
            "secondary_manual_crop": (
                ([None, None] if auto_pair_source_sizes is not None
                 else [secondary["crop_manual_x"], secondary["crop_manual_y"]])
                if secondary is not None else None
            ),
            "secondary_subject_box": list(self._subject_box(secondary) or ())
            if secondary is not None and auto_pair_source_sizes is None
            else [],
            "primary_caption": primary_caption,
            "secondary_caption": resolved_secondary_caption,
            "geometry": geometry.as_dict(),
            "capture_date_labels": capture_date_labels,
            "photo_footer_lines": photo_footer_lines,
            "photo_footer_parts": photo_footer_parts,
            "auto_pair_source_sizes": auto_pair_source_sizes,
            "auto_pair_spacing": "tight" if auto_pair_source_sizes is not None else None,
            "auto_pair_crop_policy": "center" if auto_pair_source_sizes is not None else None,
            "footer_alignment": (
                {"caption": "left_column", "date": "bottom_vertical"}
                if auto_pair_source_sizes is not None
                else {"caption": "left", "date": "right"} if auto_photo_requested else None
            ),
            "primary_caption_text_hash": primary_caption["text_hash"],
            "primary_caption_source": primary_caption["source"],
            "primary_caption_version": primary_caption["version"],
            "primary_caption_region": f"primary_{pair_caption_region}",
            "primary_caption_ratio": caption_ratios[0],
            "secondary_caption_text_hash": resolved_secondary_caption["text_hash"]
            if resolved_secondary_caption
            else None,
            "secondary_caption_source": resolved_secondary_caption["source"]
            if resolved_secondary_caption
            else None,
            "secondary_caption_version": resolved_secondary_caption["version"]
            if resolved_secondary_caption
            else None,
            "secondary_caption_region": (
                f"secondary_{pair_caption_region}" if resolved_secondary_caption else None
            ),
            "secondary_caption_ratio": caption_ratios[1] if resolved_secondary_caption else None,
            "orientation": effective_orientation,
            "profile": profile
            or str(
                device.get("panel_profile") or self.settings.get("render.profile", DEFAULT_RENDER_PROFILE)
            ),
            "requested_dither": dither,
            "device_override": str(device.get("dither") or "") or None,
            **dither_plan,
            "renderer_version": RENDERER_VERSION,
        }

    def _render_plan_image(
        self,
        plan: dict[str, Any],
        *,
        device_config: dict[str, Any] | None = None,
        orientation_metadata: list[dict[str, Any]] | None = None,
    ) -> Image.Image:
        started = time.monotonic()
        crop_x, crop_y = plan["manual_crop"]
        photo_id = str(plan["primary_photo_id"])
        layout = str(plan["layout"])
        if should_log_rate_limited(f"render-start:{layout}", interval_seconds=1):
            log_event(
                LOGGER,
                logging.DEBUG,
                "Render started",
                event="render_start",
                photo_id=photo_id,
                operation="render_photo",
                details={"layout": layout, "orientation": str(plan["orientation"])},
            )
        try:
            result = self.render_photo(
                photo_id,
                layout=layout,
                crop_x=crop_x,
                crop_y=crop_y,
                secondary_photo_id=plan["secondary_photo_id"],
                orientation=str(plan["orientation"]),
                fit_mode=str(plan["fit_mode"]),
                primary_caption=dict(plan["primary_caption"]),
                secondary_caption=(
                    dict(plan["secondary_caption"]) if plan.get("secondary_caption") else None
                ),
                device_config=device_config,
                orientation_metadata=orientation_metadata,
                calendar_display_date=plan.get("calendar_display_date"),
                capture_date_labels=plan.get("capture_date_labels"),
                photo_footer_lines=plan.get("photo_footer_lines"),
                photo_footer_parts=plan.get("photo_footer_parts"),
                auto_pair_source_sizes=plan.get("auto_pair_source_sizes"),
                auto_pair_spacing=str(plan.get("auto_pair_spacing") or "legacy"),
                expected_primary_sha256=plan.get("primary_sha256"),
                expected_secondary_sha256=plan.get("secondary_sha256"),
            )
        except Exception as exc:
            if should_log_rate_limited(
                f"render-failure:{layout}:{type(exc).__name__}", interval_seconds=5
            ):
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "Render failed",
                    event="render_failure",
                    error_code=str(getattr(exc, "code", "RENDER-005")),
                    photo_id=photo_id,
                    operation="render_photo",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    failure_class=type(exc).__name__,
                    retryable=False,
                    details={"layout": layout},
                )
            raise
        if should_log_rate_limited(f"render-success:{layout}", interval_seconds=1):
            log_event(
                LOGGER,
                logging.DEBUG,
                "Render completed",
                event="render_success",
                photo_id=photo_id,
                operation="render_photo",
                duration_ms=int((time.monotonic() - started) * 1000),
                details={"layout": layout},
            )
        return result

    def _check_composition(self, plans, devices):
        ids = self._render_plan_photo_ids(plans)
        if len({plan["orientation"] for plan in plans}) != 1:
            raise ValueError("RENDER-005 同一份發布的畫面方向必須一致")
        with self.database.session() as connection:
            skipped = connection.execute(
                "SELECT 1 FROM photo_feedback WHERE photo_id IN (SELECT value FROM json_each(?)) "
                "AND feedback_type='SKIP_TEMPORARILY' AND (expires_at IS NULL OR julianday(expires_at)>julianday('now')) "
                "AND (device_id IS NULL OR device_id IN (SELECT value FROM json_each(?))) LIMIT 1",
                (json.dumps(ids), json.dumps(devices)),
            ).fetchone()
        if skipped:
            raise ValueError("RENDER-001 畫面包含暫時略過的照片，請重新選圖")
        return str(plans[0]["orientation"])

    def _render_plan_rows(self, plans: list[dict[str, Any]]) -> list[Any]:
        ids = self._render_plan_photo_ids(plans)
        return [row for row in (self.photos.get_with_path(photo_id) for photo_id in ids) if row is not None]

    @staticmethod
    def _render_plan_photo_ids(plans: list[dict[str, Any]]) -> list[str]:
        return list(
            dict.fromkeys(
                str(photo_id)
                for plan in plans
                for photo_id in (plan["primary_photo_id"], plan["secondary_photo_id"])
                if photo_id
            )
        )

    def _manifest_render_plans(
        self,
        composition_plans: list[dict[str, Any]],
        *,
        profile_key: str,
        dither_plan: dict[str, Any],
        color_distance: str,
        dither_strength: float,
    ) -> list[dict[str, Any]]:
        """Bind immutable composition choices to one manifest's quantization."""
        profile = DISPLAY_PROFILES[profile_key]
        return [
            {
                **plan,
                "profile": profile_key,
                "panel_profile": profile.panel_profile,
                **quantization_parameters(profile, dither_plan["effective_dither"], color_distance, dither_strength),
                "requested_dither": dither_plan["requested_dither"],
                "effective_dither": dither_plan["effective_dither"],
                "override_source": dither_plan["override_source"],
                "aggregation_scope": "release",
                "epaper_contrast_risk_rule_version": dither_plan["epaper_contrast_risk_rule_version"],
                "photo_risks": list(dither_plan["photo_risks"]),
                "epaper_contrast_risk": dither_plan["epaper_contrast_risk"],
            }
            for plan in composition_plans
        ]

    @staticmethod
    def _quantization_metadata(
        profile_key: str, dither_plan: dict[str, Any], *, color_distance: str, dither_strength: float
    ) -> dict[str, Any]:
        profile = DISPLAY_PROFILES[profile_key]
        return {
            "profile_key": profile_key,
            "panel_profile": profile.panel_profile,
            **quantization_parameters(profile, dither_plan["effective_dither"], color_distance, dither_strength),
            "requested_dither": dither_plan["requested_dither"],
            "effective_dither": dither_plan["effective_dither"],
            "override_source": dither_plan["override_source"],
            "aggregation_scope": "release",
            "epaper_contrast_risk_rule_version": dither_plan["epaper_contrast_risk_rule_version"],
            "photo_risks": list(dither_plan["photo_risks"]),
        }

    @staticmethod
    def preview_revision(connection, plan):
        ids = json.dumps([plan.get("primary_photo_id"), plan.get("secondary_photo_id")])
        digest = hashlib.sha256()
        for sql, params in (
            ("SELECT key,value_json FROM settings WHERE key LIKE 'render.%' OR key IN "
             "('general.timezone','analysis.execution_mode') OR key GLOB 'analysis.side_caption_*' ORDER BY key", ()),
            ("SELECT * FROM photos WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id", (ids,)),
            ("SELECT * FROM photo_locations WHERE photo_id IN (SELECT value FROM json_each(?)) ORDER BY photo_id", (ids,)),
        ):
            for row in connection.execute(sql, params):
                digest.update(json.dumps(tuple(row), default=str).encode())
        return digest.hexdigest()

    def preview_fingerprint(
        self,
        photo_id: str,
        *,
        layout: str | None = None,
        crop_x: float | None = None,
        crop_y: float | None = None,
        secondary_photo_id: str | None = None,
        orientation: str | None = None,
        fit_mode: str | None = None,
        profile: str | None = None,
        dither: str | None = None,
        metadata_only: bool = False,
    ) -> dict[str, Any]:
        plan = self.resolve_render_plan(
            photo_id,
            metadata_only=metadata_only,
            layout=layout,
            crop_x=crop_x,
            crop_y=crop_y,
            secondary_photo_id=secondary_photo_id,
            orientation=orientation,
            fit_mode=fit_mode,
            profile=profile,
            dither=dither,
        )
        photo = self.photos.get_with_path(photo_id)
        assert photo is not None
        secondary = (
            self.photos.get_with_path(plan["secondary_photo_id"]) if plan["secondary_photo_id"] else None
        )
        layout_key = str(plan["layout"])
        effective_frame = str(plan["orientation"])
        profile_key = str(plan["profile"])
        font_reference = str(self.settings.get("render.font_path", ""))
        font_path = self.fonts.resolve(font_reference)
        font_stat = font_path.stat()
        profile_definition = DISPLAY_PROFILES[profile_key]
        # resolve_render_plan() already selected the primary/secondary photos
        # and made the one authoritative dither decision.  Recomputing here
        # could observe changed settings and drift from background pixels.
        dither_plan = {
            key: plan[key]
            for key in (
                "requested_dither",
                "effective_dither",
                "override_source",
                "auto_photo_smooth_enabled",
                "epaper_contrast_risk",
                "primary_photo_risk",
                "secondary_photo_risk",
                "photo_risks",
                "epaper_contrast_risk_rule_version",
            )
        }
        effective_dither = str(dither_plan["effective_dither"])

        def photo_version(row, *, x=None, y=None) -> dict[str, Any] | None:
            if row is None:
                return None
            effective = self._orientation_for(row)
            # A scanner SHA can outlive a replaced file. Invalidate both cache
            # tiers using metadata only. The worker still verifies the bytes.
            source = safe_join(Path(row["root_path"]), row["relative_path"], decode_url=False)
            try:
                stat = source.stat()
            except OSError as exc:
                raise ImageSourceError("RENDER-005", "原始照片無法讀取，請重新掃描", 409) from exc
            return {
                "source_stat": [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns],
                "sha256": str(row["sha256"] or ""),
                "exif_normalized": True,
                "exif_orientation_original": row["exif_orientation_original"],
                "effective_visual_orientation": effective.rotation_degrees,
                "orientation_source": effective.source,
                "ai_orientation": row["visual_orientation_rotation_cw"],
                "ai_orientation_updated_at": row["updated_at"],
                "manual_orientation": row["manual_orientation_rotation_cw"],
                "manual_orientation_updated_at": row["manual_orientation_updated_at"],
                "manual_crop": [
                    x if x is not None else row["crop_manual_x"],
                    y if y is not None else row["crop_manual_y"],
                ],
                "auto_focus": [row["crop_focus_x"], row["crop_focus_y"]],
                "subject_box": list(self._subject_box(row) or ()),
                "photo_updated_at": row["updated_at"],
                "epaper_contrast_risk": calculate_epaper_contrast_risk(row),
            }

        with self.database.session() as connection:
            analysis = connection.execute(
                f"""
                SELECT id,side_caption,semantic_json,created_at
                FROM photo_analysis WHERE photo_id=?
                ORDER BY {preferred_analysis_order_sql()} LIMIT 1
                """,
                (photo_id,),
            ).fetchone()
        side_caption = str(analysis["side_caption"] or "") if analysis else ""
        semantic = str(analysis["semantic_json"] or "") if analysis else ""
        weather_snapshot = (
            self.weather.snapshot_fingerprint()
            if self.weather is not None and layout_key == "weather_sensor"
            else None
        )
        if layout_key == "weather_sensor" and (
            weather_snapshot is None or weather_snapshot.get("snapshot") is None
        ):
            # A Web process without the Worker's in-memory Weather snapshot must
            # not reuse a preview across observations. The completed Job returns
            # its owner-bound background result directly.
            weather_snapshot = {
                "cache_scope": "single_job",
                "request_nonce": datetime.now(timezone.utc).isoformat(),
            }
        location_text = self.location_name(photo)
        with self.database.transaction(immediate=False) as connection:
            revision = self.preview_revision(connection, plan)
        return {
            "snapshot_revision": revision,
            "preview_quantized": False,
            "render_plan": plan,
            "primary_photo": photo_version(photo, x=crop_x, y=crop_y),
            "secondary_photo": photo_version(secondary),
            "analysis": {
                "id": int(analysis["id"]) if analysis else None,
                "created_at": analysis["created_at"] if analysis else None,
                "side_caption_hash": hashlib.sha256(side_caption.encode("utf-8")).hexdigest(),
                "semantic_hash": hashlib.sha256(semantic.encode("utf-8")).hexdigest(),
                "caption_wrap_enabled": bool(self.settings.get("render.caption_wrap_enabled", False)),
                "caption_max_lines": int(self.settings.get("render.caption_max_lines", 2)),
                "caption_min_font_size": int(self.settings.get("render.caption_min_font_size", 17)),
            },
            "render_settings": {
                "content_mode": content_mode(self.settings),
                "fit_mode": fit_mode or str(self.settings.get("render.fit_mode", "cover")),
                "layout": layout_key,
                "frame_orientation": effective_frame,
                "profile": profile_key,
                "panel_profile": profile_definition.panel_profile,
                "palette_version": profile_definition.palette_version,
                "custom_palette_hash": None,
                "dither": effective_dither,
                **dither_plan,
                "color_distance": str(self.settings.get("render.color_distance", "oklab")),
                "strength": float(self.settings.get("render.dither_strength", 1.0)),
                "linear_light": False,
                "preset": layout_key,
                "show_location": bool(self.settings.get("render.show_location", True)),
                "show_capture_date": bool(self.settings.get("render.show_capture_date", True)),
                "timezone": str(self.settings.get("general.timezone", "Asia/Taipei")),
                "weather_enabled": bool(self.settings.get("render.weather_enabled", False)),
                # The web preview is rotated after quantization. Panel bytes stay portrait.
                "output_dimensions": [800, 480] if effective_frame == "landscape" else [480, 800],
            },
            "font_version": {
                "resolved_identifier": hashlib.sha256(str(font_path).encode("utf-8")).hexdigest(),
                "size": font_stat.st_size,
                "mtime_ns": font_stat.st_mtime_ns,
                "sha256": self.fonts.digest(font_path),
            },
            "weather_snapshot": weather_snapshot,
            "indoor_snapshot": self._latest_indoor() if layout_key == "weather_sensor" else None,
            "location_snapshot": hashlib.sha256(location_text.encode("utf-8")).hexdigest(),
            "renderer_version": RENDERER_VERSION,
        }

    def location_name(self, photo) -> str:
        if not bool(self.settings.get("render.show_location", True)):
            return ""
        place = PhotoLocationRepository(self.photos.database).get(photo)
        landmark = place.visual_landmark_label if place else ""
        latitude, longitude = photo["gps_lat"], photo["gps_lon"]
        if latitude is None or longitude is None:
            return landmark
        location = place.administrative_label if place and not place.source.startswith("offline-city-index") else ""
        if not location and self.locations is not None and not (place and place.precision == "boundary"):
            location = self.locations.resolve(
                latitude, longitude,
                max_distance_km=float(self.settings.get("render.location_max_distance_km", 80)),
            )
        if location and landmark and landmark != location:
            return f"{location}・{landmark}"
        return location or landmark

    @staticmethod
    def _fit_line(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> str:
        return _fit_caption_line(draw, text, font, width)

    @staticmethod
    def _captured_date(value: Any) -> date | None:
        return parse_photo_date(value)

    def _today(self) -> date:
        return current_local_date(str(self.settings.get("general.timezone", "Asia/Taipei")))

    def _fonts(self, text: str) -> dict[str, ImageFont.FreeTypeFont]:
        font_path = self.fonts.resolve(str(self.settings.get("render.font_path", "")))
        self.fonts.validate(font_path, text)
        return {
            "hero": ImageFont.truetype(str(font_path), 44),
            "large": ImageFont.truetype(str(font_path), 32),
            "body": ImageFont.truetype(str(font_path), 24),
            "meta": ImageFont.truetype(str(font_path), 20),
            "small": ImageFont.truetype(str(font_path), 18),
            "tiny": ImageFont.truetype(str(font_path), 15),
        }

    @staticmethod
    def _subject_box(photo) -> tuple[float, float, float, float] | None:
        values = (
            photo["crop_subject_left"],
            photo["crop_subject_top"],
            photo["crop_subject_right"],
            photo["crop_subject_bottom"],
        )
        if any(value is None for value in values):
            return None
        return tuple(float(value) for value in values)  # type: ignore[return-value]

    def _fit_photo(
        self,
        source: Image.Image,
        photo,
        size: tuple[int, int],
        crop_x: float | None,
        crop_y: float | None,
        fit_mode: str = "stretch_fill",
    ) -> Image.Image:
        if fit_mode == "stretch_fill":
            return source.resize(size, Image.Resampling.LANCZOS)
        if fit_mode == "contain":
            contained = ImageOps.contain(source, size, Image.Resampling.LANCZOS)
            canvas = Image.new("RGB", size, "white")
            canvas.paste(
                contained,
                ((size[0] - contained.width) // 2, (size[1] - contained.height) // 2),
            )
            return canvas
        manual = crop_x is not None or photo["crop_manual_x"] is not None
        focus_x = float(
            crop_x
            if crop_x is not None
            else photo["crop_manual_x"]
            if photo["crop_manual_x"] is not None
            else photo["crop_focus_x"]
            if photo["crop_focus_x"] is not None
            else 0.5
        )
        focus_y = float(
            crop_y
            if crop_y is not None
            else photo["crop_manual_y"]
            if photo["crop_manual_y"] is not None
            else photo["crop_focus_y"]
            if photo["crop_focus_y"] is not None
            else 0.5
        )
        focus_x = focus_x if 0.0 <= focus_x <= 1.0 else 0.5
        focus_y = focus_y if 0.0 <= focus_y <= 1.0 else 0.5
        # Automatic features use the EXIF-normalized scan. Manual controls
        # already refer to the final, visually rotated image.
        box = None if manual else self._subject_box(photo)
        if not manual:
            turns = self._orientation_for(photo).rotation_degrees // 90
            for _ in range(turns):
                focus_x, focus_y = 1.0 - focus_y, focus_x
                if box is not None:
                    left, top, right, bottom = box
                    box = (1.0 - bottom, left, 1.0 - top, right)
        return fit_with_focus(
            source,
            size,
            focus_x=focus_x,
            focus_y=focus_y,
            subject_box=box,
        )

    def _caption_analyses(self, photo_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch the newest usable caption analysis per photo in one bounded query."""
        ids = list(dict.fromkeys(str(photo_id) for photo_id in photo_ids if photo_id))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        # Match Python str.strip() for historical captions, including ideographic spaces.
        whitespace = (
            "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
            "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
            "\u2028\u2029\u202f\u205f\u3000"
        )
        with self.database.session() as connection:
            rows = connection.execute(
                f"""
                SELECT a.photo_id,a.side_caption,a.provider,a.model,a.stage,a.score_kind,
                       a.prompt_version,a.schema_version,a.created_at,a.analysis_source
                FROM photos p
                JOIN photo_analysis a ON a.id=(
                    SELECT candidate.id FROM photo_analysis candidate WHERE candidate.photo_id=p.id
                    ORDER BY (NULLIF(TRIM(candidate.side_caption, ?),'') IS NULL),
                             {preferred_analysis_order_sql('candidate')}
                    LIMIT 1
                )
                WHERE p.id IN ({placeholders})
                """,  # noqa: S608 -- placeholders are generated from a small in-memory list.
                (whitespace, *ids),
            )
            return {str(row["photo_id"]): dict(row) for row in rows}

    def _caption_text(self, photo_id: str, analysis: dict[str, Any] | None) -> str:
        """Return the canonical model side-caption for rendering."""
        if content_mode(self.settings) == "photo_only":
            return ""
        row = analysis
        if row is None:
            return ""
        from inktime.app.domain.analysis.schema import visible_caption
        return visible_caption(str(row.get("side_caption") or ""))

    def _caption(self, photo_id: str) -> str:
        if content_mode(self.settings) == "photo_only":
            return ""
        override = self._photo_level_caption_override(photo_id)
        if override is not None:
            return override["text"]
        return self._caption_text(photo_id, self._caption_analyses([photo_id]).get(photo_id))

    def _photo_level_caption_override(self, photo_id: str) -> dict[str, str] | None:
        """Read the durable photo-level review caption, if it is non-empty."""
        with self.database.session() as connection:
            row = connection.execute(
                """
                SELECT caption_override,updated_at,updated_by
                FROM photo_reviews
                WHERE photo_id=? AND analysis_id IS NULL
                ORDER BY id DESC LIMIT 1
                """,
                (str(photo_id),),
            ).fetchone()
        if row is None:
            return None
        text = str(row["caption_override"] or "").strip()
        if not text:
            return None
        return {
            "text": text,
            "updated_at": str(row["updated_at"] or ""),
            "updated_by": str(row["updated_by"] or ""),
        }

    def _caption_records(self, photos: list[Any], display_date: date) -> dict[str, dict[str, Any]]:
        analyses = self._caption_analyses([str(photo["id"]) for photo in photos])
        return {
            str(photo["id"]): self._caption_record(photo, display_date, analyses.get(str(photo["id"])))
            for photo in photos
        }

    def _caption_record(
        self, photo, display_date: date, analysis: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        photo_id = str(photo["id"])
        if analysis is None:
            analysis = self._caption_analyses([photo_id]).get(photo_id)
        override = self._photo_level_caption_override(photo_id)
        caption = "" if override is not None else self._caption_text(photo_id, analysis)
        provider = str((analysis or {}).get("provider") or "").strip()
        is_ai_caption = bool(
            caption and str((analysis or {}).get("score_kind") or "") == SEMANTIC_SCORE_KIND
        )
        source_detail = (
            {
                "provider_id": provider,
                "model": str((analysis or {}).get("model") or ""),
                "stage": str((analysis or {}).get("stage") or ""),
                "prompt_version": str((analysis or {}).get("prompt_version") or ""),
                "schema_version": (analysis or {}).get("schema_version"),
            }
            if is_ai_caption
            else {}
        )
        maximum_characters = int(self.settings.get("analysis.side_caption_max_chars", DEFAULT_SIDE_CAPTION_MAX_CHARS))
        if is_ai_caption:
            # A tighter generation limit must not slice a previously accepted
            # model sentence. Its original text remains a frozen render input.
            maximum_characters = max(maximum_characters, len(caption))
        record = build_local_caption(
            photo_id=photo_id,
            captured_at=photo["captured_at"],
            display_date=display_date,
            timezone=str(self.settings.get("general.timezone", "Asia/Taipei")),
            known_location=self.location_name(photo),
            manual_caption=override["text"] if override is not None else None,
            existing_side_caption=caption,
            existing_caption_source="ai_side_caption" if is_ai_caption else None,
            existing_caption_is_ai_generated=is_ai_caption if caption else None,
            source_detail=source_detail,
            source_updated_at=str((analysis or {}).get("created_at") or "") or None,
            maximum_characters=maximum_characters,
        )
        # Freeze the visible date together with the caption's photo identity.
        # A queued render must not read a different date or visibility setting.
        record["capture_date_label"] = (
            self._date_label(self._captured_date(record["capture_date"]))
            if bool(self.settings.get("render.show_capture_date", True))
            else ""
        )
        if override is not None:
            record.update(
                {
                    "source": "manual_override",
                    "is_ai_generated": False,
                    "source_detail": {
                        key: value
                        for key, value in {
                            "updated_by": override["updated_by"],
                            "updated_at": override["updated_at"],
                        }.items()
                        if value
                    },
                    "source_updated_at": override["updated_at"] or None,
                }
            )
        return self._presentation_caption(record)

    def _presentation_caption(self, record: dict[str, Any]) -> dict[str, Any]:
        if content_mode(self.settings) != "photo_only":
            return record
        return {
            **record, "text": "", "source": "photo_only", "is_ai_generated": False,
            "text_hash": hashlib.sha256(b"").hexdigest(),
            "source_detail": {}, "source_updated_at": None,
        }

    def _bound_caption_record(self, record: Any, photo_id: str) -> dict[str, Any]:
        bound = dict(record)
        if str(bound.get("photo_id") or "") != str(photo_id):
            raise ValueError("RENDER-005 Caption 與照片識別不一致")
        return self._presentation_caption(bound)

    @staticmethod
    def _compact_photo_caption(record: dict[str, Any]) -> dict[str, Any]:
        if record.get("source") not in {"local_capture_date", "local_location_year", "local_fallback"}:
            return record
        text = "把這一刻，好好收藏。"
        return {
            **record, "text": text, "source": "local_footer_fallback",
            "text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "is_ai_generated": False, "source_detail": {}, "source_updated_at": None,
        }

    def _caption_legacy(self, photo_id: str) -> str:
        """Compatibility implementation retained for old call sites during migration."""
        with self.database.session() as connection:
            row = connection.execute(
                f"SELECT side_caption,semantic_json FROM photo_analysis WHERE photo_id=? ORDER BY {preferred_analysis_order_sql()} LIMIT 1",
                (photo_id,),
            ).fetchone()
        if row is None:
            return ""
        from inktime.app.domain.analysis.schema import visible_caption
        return visible_caption(str(row["side_caption"] or ""))

    def _draw_footer_caption(
        self, draw, text: str, *, x: int, top: int, bottom: int, width: int, fill: str = "black"
    ) -> None:
        font_path = self.fonts.resolve(str(self.settings.get("render.font_path", "")))
        wrap_enabled = bool(self.settings.get("render.caption_wrap_enabled", False))
        if not wrap_enabled:
            self._activity("caption_footer_single_line", "Footer Caption 維持單行截斷", wrap_enabled=False)
            draw_caption_footer(
                draw,
                text,
                font_path=font_path,
                x=x,
                top=top,
                bottom=bottom,
                width=width,
                fill=fill,
            )
            return
        rendered = draw_caption_footer(
            draw,
            text,
            font_path=font_path,
            x=x,
            top=top,
            bottom=bottom,
            width=width,
            fill=fill,
            wrap_enabled=True,
            maximum_lines=int(self.settings.get("render.caption_max_lines", 2)),
            minimum_font_size=int(self.settings.get("render.caption_min_font_size", 17)),
        )
        if rendered is not None:
            lines, font_size = rendered
            self._activity(
                "caption_footer_wrapped",
                "Footer Caption 已套用多行換行",
                wrap_enabled=True,
                lines=lines,
                font_size=font_size,
            )

    @staticmethod
    def _adaptive_orientation_sql(frame_orientation: str) -> str:
        """Return a metadata-only opposite-orientation predicate for bounded SQL phases."""
        desired = pair_orientation(frame_orientation)
        override_swap = """
            CASE
              WHEN p.manual_orientation_rotation_cw IN (90,270) THEN 1
              WHEN p.manual_orientation_rotation_cw IN (0,180) THEN 0
              WHEN p.visual_orientation_rotation_cw IN (90,270)
                   AND p.visual_orientation_ambiguous=0
                   AND p.visual_orientation_confidence>=0.95 THEN 1
              ELSE 0
            END
        """
        swap = override_swap
        effective_width = f"CASE WHEN ({swap})=1 THEN p.height ELSE p.width END"
        effective_height = f"CASE WHEN ({swap})=1 THEN p.width ELSE p.height END"
        if desired == "portrait":
            return f"p.width>0 AND p.height>0 AND ({effective_width})*10<({effective_height})*9"
        return f"p.width>0 AND p.height>0 AND ({effective_width})*10>({effective_height})*11"

    def _adaptive_candidate_rows(
        self,
        *,
        frame_orientation: str,
        where_sql: str,
        parameters: tuple[Any, ...],
        order_sql: str,
        limit: int,
        recent_mode: str,
        order_parameters: tuple[Any, ...] = (),
        score_kind: str = SEMANTIC_SCORE_KIND,
    ) -> list[Any]:
        orientation_sql = self._adaptive_orientation_sql(frame_orientation)
        # SQLite treats naive legacy times as UTC. Keep invalid confirmed timestamps in the recent tier.
        recent_exists_sql = """
            (p.display_count>0 AND COALESCE(julianday(p.last_displayed_at),julianday('now'))>=julianday('now','-14 days'))
        """
        if recent_mode == "fresh":
            recent_sql = f"NOT ({recent_exists_sql})"
        elif recent_mode == "recent":
            recent_sql = recent_exists_sql
        else:
            raise ValueError(f"Unsupported adaptive recent mode: {recent_mode}")
        predicate = (
            RenderCandidateRepository.SEMANTIC_SQL_PREDICATE
            if score_kind == SEMANTIC_SCORE_KIND
            else RenderCandidateRepository.LOCAL_SQL_PREDICATE
        )
        available = []
        for page in range(4):
            with self.database.session() as connection:
                rows = connection.execute(
                    f"""
                    SELECT p.*,l.root_path,a.types_json,a.semantic_json,a.raw_json,a.schema_version,a.score_kind,
                           (p.display_count>0) ever_displayed,
                           (p.display_count>0 AND COALESCE(julianday(p.last_displayed_at),julianday('now'))>=julianday('now','-14 days')) recently_displayed
                    FROM photos p JOIN libraries l ON l.id=p.library_id
                    LEFT JOIN photo_analysis a ON a.id=(
                        SELECT latest.id FROM photo_analysis latest WHERE latest.photo_id=p.id
                        ORDER BY {preferred_analysis_order_sql('latest')} LIMIT 1
                    )
                    WHERE {predicate}
                      AND p.id<>? AND ({orientation_sql}) AND ({recent_sql}) AND ({where_sql})
                      AND NOT EXISTS (SELECT 1 FROM photo_feedback f WHERE f.photo_id=p.id
                          AND f.feedback_type='SKIP_TEMPORARILY'
                          AND (f.expires_at IS NULL OR julianday(f.expires_at)>julianday('now'))
                          AND (f.device_id IS NULL OR f.device_id IN (SELECT value FROM json_each(?))))
                    ORDER BY {order_sql} LIMIT ? OFFSET ?
                    """,
                    (*parameters, json.dumps(self._selection_devices.get()), *order_parameters, int(limit), page * limit),
                ).fetchall()
            available.extend(self._available_adaptive_candidates(list(rows)))
            if len(available) >= limit or len(rows) < limit:
                return available[:limit]
        LOGGER.warning("Adaptive pair search reached page limit, eligible=%d", len(available))
        return available

    def _adaptive_pair_metadata(self, primary: dict[str, Any]) -> None:
        with self.database.session() as connection:
            primary_analysis = connection.execute(
                f"SELECT types_json,semantic_json FROM photo_analysis WHERE photo_id=? ORDER BY {preferred_analysis_order_sql()} LIMIT 1",
                (str(primary["id"]),),
            ).fetchone()
        if primary_analysis is not None:
            try:
                semantic = json.loads(str(primary_analysis["semantic_json"] or "{}"))
                values = semantic.get("values", {}) if isinstance(semantic, dict) else {}
                primary["city"] = values.get("city_candidate")
                primary["types"] = json.loads(str(primary_analysis["types_json"] or "[]"))
            except (TypeError, ValueError, json.JSONDecodeError):
                pass

    def _selection_score_kind(self) -> str:
        """Choose the domain for a single-domain history or pair query."""
        if content_mode(self.settings) == "photo_only":
            return LOCAL_QUALITY_SCORE_KIND
        return SEMANTIC_SCORE_KIND

    def _photo_score_kind(self, photo: dict[str, Any]) -> str:
        if content_mode(self.settings) == "photo_only":
            return LOCAL_QUALITY_SCORE_KIND
        return SEMANTIC_SCORE_KIND

    def _available_adaptive_candidates(self, rows: list[Any]) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for stored in rows:
            row = dict(stored)
            safe = (self.candidates.local_safety_passed(row) if content_mode(self.settings) == "photo_only"
                    else self.candidates.safety_passed(row))
            if not self.candidates.available(row) or not safe:
                continue
            try:
                semantic = json.loads(str(row.get("semantic_json") or "{}"))
                values = semantic.get("values", {}) if isinstance(semantic, dict) else {}
                row["city"] = values.get("city_candidate")
                row["types"] = json.loads(str(row.get("types_json") or "[]"))
            except (TypeError, ValueError, json.JSONDecodeError):
                row["city"], row["types"] = None, []
            candidates.append(row)
        return candidates

    def _select_auto_photo_pair_candidate(
        self, primary: dict[str, Any], *, frame_orientation: str, target_date: date | None = None,
    ) -> dict[str, Any] | None:
        rows = self._auto_photo_candidate_pool(target_date=target_date)
        for allowed in self._auto_candidate_stages(rows):
            candidate = select_pair_candidate(primary, allowed, frame_orientation=frame_orientation)
            if candidate is not None:
                return candidate
        return None

    def _select_adaptive_pair_candidate(
        self, primary: dict[str, Any], *, frame_orientation: str, target_date: date | None = None,
    ) -> dict[str, Any] | None:
        """Select fresh first through bounded date and nearest-any-date SQL phases."""
        if content_mode(self.settings) != "photo_only" and execution_mode(self.settings) == "seasonal_ai":
            # The secondary source is subject to the same target-day window,
            # including a future offline slot, as the initial selection.
            rows = self._auto_photo_candidate_pool(target_date=target_date)
            for allowed in self._auto_candidate_stages(rows):
                candidate = select_pair_candidate(primary, allowed, frame_orientation=frame_orientation)
                if candidate is not None:
                    return candidate
            return None
        score_kind = self._photo_score_kind(primary)
        self._adaptive_pair_metadata(primary)
        primary_date_text = str(primary.get("captured_date") or primary.get("captured_at") or "")[:10]
        try:
            primary_date = date.fromisoformat(primary_date_text)
        except ValueError:
            primary_date = None

        def select(rows: list[Any]) -> dict[str, Any] | None:
            return select_pair_candidate(
                primary,
                rows,
                frame_orientation=frame_orientation,
            )

        captured_date_sql = "COALESCE(p.captured_date,substr(p.captured_at,1,10))"
        primary_id = str(primary["id"])
        primary_timestamp = str(primary.get("captured_at") or primary_date_text)

        def select_pass(recent_mode: str) -> dict[str, Any] | None:
            if primary_date is None:
                rows = self._adaptive_candidate_rows(
                    frame_orientation=frame_orientation,
                    score_kind=score_kind,
                    where_sql="1=1",
                    parameters=(primary_id,),
                    order_sql="p.captured_at DESC,p.id DESC",
                    limit=300,
                    recent_mode=recent_mode,
                )
                return select(rows)

            day = primary_date.isoformat()
            lower_three = (primary_date - timedelta(days=3)).isoformat()
            upper_three = (primary_date + timedelta(days=3)).isoformat()
            lower_seven = (primary_date - timedelta(days=7)).isoformat()
            upper_seven = (primary_date + timedelta(days=7)).isoformat()
            distance_order = (
                f"ABS(julianday(COALESCE(p.captured_at,{captured_date_sql}))-julianday(?)),"
                "p.id DESC"
            )
            phases = (
                (
                    f"{captured_date_sql}=?",
                    (primary_id, day),
                    distance_order,
                ),
                (
                    f"{captured_date_sql} BETWEEN ? AND ? AND {captured_date_sql}<>?",
                    (primary_id, lower_three, upper_three, day),
                    distance_order,
                ),
                (
                    f"{captured_date_sql} BETWEEN ? AND ? "
                    f"AND {captured_date_sql} NOT BETWEEN ? AND ?",
                    (
                        primary_id,
                        lower_seven,
                        upper_seven,
                        lower_three,
                        upper_three,
                    ),
                    distance_order,
                ),
            )
            for where_sql, parameters, order_sql in phases:
                rows = self._adaptive_candidate_rows(
                    frame_orientation=frame_orientation,
                    score_kind=score_kind,
                    where_sql=where_sql,
                    parameters=parameters,
                    order_sql=order_sql,
                    order_parameters=(primary_timestamp,),
                    limit=300,
                    recent_mode=recent_mode,
                )
                if candidate := select(rows):
                    return candidate

            older = self._adaptive_candidate_rows(
                frame_orientation=frame_orientation,
                score_kind=score_kind,
                where_sql=f"{captured_date_sql}<?",
                parameters=(primary_id, lower_seven),
                order_sql=f"{captured_date_sql} DESC,p.id DESC",
                limit=300,
                recent_mode=recent_mode,
            )
            newer = self._adaptive_candidate_rows(
                frame_orientation=frame_orientation,
                score_kind=score_kind,
                where_sql=f"{captured_date_sql}>?",
                parameters=(primary_id, upper_seven),
                order_sql=f"{captured_date_sql} ASC,p.id DESC",
                limit=300,
                recent_mode=recent_mode,
            )
            if candidate := select([*older, *newer]):
                return candidate

            undated = self._adaptive_candidate_rows(
                frame_orientation=frame_orientation,
                score_kind=score_kind,
                where_sql="p.captured_date IS NULL AND p.captured_at IS NULL",
                parameters=(primary_id,),
                order_sql="p.id DESC",
                limit=100,
                recent_mode=recent_mode,
            )
            return select(undated)

        for recent_mode in ("fresh", "recent"):
            if candidate := select_pass(recent_mode):
                return candidate
        return None

    @staticmethod
    def _fit_compact_pair_photo(
        source: Image.Image, size: tuple[int, int], *, fit_mode: str,
    ) -> Image.Image:
        # Only normal centred fitting; no subject, focus or additional zoom.
        if fit_mode != "contain":
            return ImageOps.fit(source, size, Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        canvas = Image.new("RGB", size, "white")
        fitted = ImageOps.contain(source, size, Image.Resampling.LANCZOS)
        try:
            canvas.paste(fitted, (
                (size[0] - fitted.width) // 2,
                (size[1] - fitted.height) // 2,
            ))
        finally:
            fitted.close()
        return canvas

    def _draw_compact_pair_captions(
        self, canvas: Image.Image, geometry: LayoutGeometry,
        records: tuple[dict[str, Any], dict[str, Any]], parts: dict[str, dict[str, str]],
    ) -> None:
        """A single readable column to each photo's left; dates never share IDs."""
        for record, caption_box in zip(records, geometry.caption_rects, strict=True):
            metadata = parts.get(str(record["photo_id"]), {})
            self._draw_adaptive_pair_caption(
                canvas, {**record, "capture_date_label": metadata.get("date", ""),
                         "capture_place_label": metadata.get("location", "")}, caption_box,
                left_side=True,
            )

    @staticmethod
    def _vertical_caption_run(
        draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont,
    ) -> list[tuple[str, tuple[float, float, float, float], int]]:
        """Center short glyphs in their cells; punctuation uses a compact cell."""
        runs = []
        for character in text:
            if character.isspace():
                continue
            bounds = draw.textbbox((0, 0), character, font=font)
            ink_height = int(bounds[3] - bounds[1])
            size = int(font.size)
            advance = max(ink_height + 2, size // 2) if character in "，。！？、；：,.!?;:" else max(size + 1, ink_height + 1)
            runs.append((character, bounds, advance))
        return runs

    def _compact_pair_text_layout(
        self, draw: ImageDraw.ImageDraw, *, font_path: Path,
        date_lines: list[str], place: str, sentence: str, width: int, height: int,
    ) -> dict[str, Any]:
        """Keep upright place glyphs readable; never shrink them into tiny rows."""
        dates = []
        for size in range(19, 13, -1):
            date_font = cast(ImageFont.FreeTypeFont, ImageFont.load_default(size=size))
            bounds = [draw.textbbox((0, 0), line, font=date_font) for line in date_lines]
            if all(box[2] - box[0] <= width for box in bounds):
                dates = [(line, date_font, int(box[3] - box[1]) + 3)
                         for line, box in zip(date_lines, bounds, strict=True)]
                break
        date_height = sum(step for _line, _font, step in dates)
        gap = (8 if sentence and (place or dates) else 0) + (8 if place and dates else 0)

        def columns(runs, count):
            length = max(1, (len(runs) + count - 1) // count)
            return [runs[index:index + length] for index in range(0, len(runs), length)]

        for sentence_size in range(20, 16, -1):
            sentence_font = ImageFont.truetype(str(font_path), sentence_size)
            sentence_runs = self._vertical_caption_run(draw, sentence, sentence_font)
            sentence_height = sum(run[2] for run in sentence_runs)
            place_font = ImageFont.truetype(str(font_path), min(18, sentence_size - 1))
            place_runs = self._vertical_caption_run(draw, place, place_font)
            max_columns = max(1, min(2, (width + 3) // (int(place_font.size) + 3)))
            for count in range(1, max_columns + 1):
                place_columns = columns(place_runs, count)
                place_height = max((sum(run[2] for run in column) for column in place_columns), default=0)
                if sentence_height + place_height + date_height + gap <= height:
                    return {"sentence": sentence_runs, "sentence_font": sentence_font,
                            "place": place_columns, "place_font": place_font, "dates": dates}

        # Preserve legibility for unusually long legacy captions/landmarks.
        # Ellipses affect display only; the stored caption/location stay intact.
        sentence_font = ImageFont.truetype(str(font_path), 17)
        place_font = ImageFont.truetype(str(font_path), 16)
        sentence_runs = self._vertical_caption_run(draw, sentence, sentence_font)
        place_runs = self._vertical_caption_run(draw, place, place_font)
        minimum_place_height = max((run[2] for run in place_runs), default=0) * min(3, len(place_runs))
        sentence_budget = max(0, height - date_height - gap - minimum_place_height)
        if sum(run[2] for run in sentence_runs) > sentence_budget:
            ellipsis = self._vertical_caption_run(draw, "…", sentence_font)
            while sentence_runs and sum(run[2] for run in sentence_runs + ellipsis) > sentence_budget:
                sentence_runs.pop()
            sentence_runs += ellipsis if sentence_budget >= ellipsis[0][2] else []
        place_budget = max(0, height - date_height - gap - sum(run[2] for run in sentence_runs))
        count = max(1, min(2, (width + 3) // (int(place_font.size) + 3)))
        visible = list(place_runs)
        while visible and max(sum(run[2] for run in column) for column in columns(visible, count)) > place_budget:
            visible.pop()
        if len(visible) < len(place_runs) and visible:
            ellipsis = self._vertical_caption_run(draw, "…", place_font)
            while visible:
                candidate = visible[:-1] + ellipsis
                if max(sum(run[2] for run in column) for column in columns(candidate, count)) <= place_budget:
                    visible = candidate
                    break
                visible.pop()
        return {"sentence": sentence_runs, "sentence_font": sentence_font,
                "place": columns(visible, count), "place_font": place_font, "dates": dates}

    def _draw_adaptive_pair_caption(
        self, canvas: Image.Image, record: dict[str, Any], box: Rect, *, left_side: bool,
    ) -> None:
        """Draw one frozen caption only inside its photo's authoritative region."""
        text = str(record["text"])
        date_label = str(record.get("capture_date_label") or "")
        if left_side:
            draw = ImageDraw.Draw(canvas)
            draw.rectangle((box.x, box.y, box.right, box.bottom), fill="white")
            font_path = self.fonts.resolve(str(self.settings.get("render.font_path", "")))
            layout = self._compact_pair_text_layout(
                draw, font_path=font_path, date_lines=self._pair_date_lines(date_label),
                place=str(record.get("capture_place_label") or "").strip(), sentence="".join(text.split()),
                width=max(1, box.width - 4), height=max(0, box.height - 12),
            )

            def paint_vertical(runs, font, center_x, top):
                for character, bounds, advance in runs:
                    ink_width, ink_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
                    draw.text((center_x - ink_width / 2 - bounds[0], top + (advance - ink_height) / 2 - bounds[1]),
                              character, font=font, fill="black")
                    top += advance

            center_x = box.x + box.width / 2
            paint_vertical(layout["sentence"], layout["sentence_font"], center_x, box.y + 6)
            date_height = sum(step for _line, _font, step in layout["dates"])
            date_top = box.bottom - 6 - date_height
            line_top = date_top
            for line, font, advance in layout["dates"]:
                bounds = draw.textbbox((0, 0), line, font=font)
                draw.text((center_x - (bounds[2] - bounds[0]) / 2 - bounds[0], line_top - bounds[1]),
                          line, font=font, fill="black")
                line_top += advance
            place_height = max((sum(run[2] for run in column) for column in layout["place"]), default=0)
            place_top = date_top - (8 if layout["dates"] else 0) - place_height
            step = layout["place_font"].size + 3
            for index, column in enumerate(layout["place"]):
                # Traditional vertical text reads down, then right to left.
                x = center_x + ((len(layout["place"]) - 1) / 2 - index) * step
                paint_vertical(column, layout["place_font"], x, place_top)
            return

        draw = ImageDraw.Draw(canvas)
        draw.rectangle((box.x, box.y, box.right, box.bottom), fill="white")
        draw.line((box.x + 8, box.y + 2, box.right - 8, box.y + 2), fill="#1d2822", width=1)
        caption_top = box.y + 8
        place = str(record.get("capture_place_label") or "").strip()
        if date_label or place:
            font_path = self.fonts.resolve(str(self.settings.get("render.font_path", "")))
            date_font = ImageFont.truetype(str(font_path), 10)
            for index, line in enumerate(self._pair_date_lines(date_label)):
                draw.text((box.right - 12, caption_top + index * 12), line, font=date_font, fill="#17221c", anchor="rt")
            if place:
                place = self._fit_line(draw, place, date_font, max(1, box.width - 88))
                draw.text((box.x + 12, caption_top + 6), place, font=date_font, fill="#17221c")
            caption_top += 28
        self._draw_footer_caption(
            draw,
            text,
            x=box.x + 12,
            top=caption_top,
            bottom=box.bottom - 6,
            width=max(1, box.width - 24),
            fill="#17221c",
        )

    @staticmethod
    def _physical_frame(canvas: Image.Image, orientation: str) -> Image.Image:
        """橫向先以 800×480 排版，再順時針旋轉成韌體固定的 480×800。"""
        if orientation == "landscape":
            return canvas.transpose(Image.Transpose.ROTATE_270)
        return canvas

    def _ensure_render_features(self, photo, path: Path):
        """延遲補算舊照片的本機構圖資料；不呼叫模型，也不改動原始檔。"""
        needs_crop = photo["crop_focus_x"] is None
        needs_e6 = photo["e6_score"] is None
        if not needs_crop and not needs_e6:
            return photo
        digest = str(photo["sha256"] or "")
        if len(digest) != 64:
            return photo
        with load_rgb(path, 512, expected_content_sha256=digest) as sample:
            if needs_crop:
                self.photos.update_crop_analysis(str(photo["id"]), analyze_crop_focus(sample), expected_sha=digest)
            if needs_e6:
                self.photos.update_e6_suitability(str(photo["id"]), evaluate_e6_suitability(sample), expected_sha=digest)
        return self.photos.get_with_path(str(photo["id"])) or photo

    def ensure_photo_features(self, photo_id: str):
        """讓舊照片在詳情或渲染頁第一次使用時取得本機構圖資料。"""
        photo = self.photos.get_with_path(photo_id)
        if photo is None:
            raise KeyError(photo_id)
        path = safe_join(Path(photo["root_path"]), photo["relative_path"], decode_url=False)
        if not path.is_file():
            return photo
        assert_source_content(path, photo["sha256"])
        return self._ensure_render_features(photo, path)

    @staticmethod
    def _orientation_for(photo) -> EffectiveOrientation:
        keys = photo.keys()
        return resolve_effective_orientation(
            exif_orientation=original_exif_orientation(photo),
            manual_rotation_cw=photo["manual_orientation_rotation_cw"]
            if "manual_orientation_rotation_cw" in keys
            else None,
            ai_rotation_cw=photo["visual_orientation_rotation_cw"]
            if "visual_orientation_rotation_cw" in keys
            else None,
            ai_confidence=photo["visual_orientation_confidence"]
            if "visual_orientation_confidence" in keys
            else None,
            ai_ambiguous=bool(photo["visual_orientation_ambiguous"])
            if "visual_orientation_ambiguous" in keys
            else True,
        )

    def _load_oriented_photo(
        self,
        photo,
        path: Path,
        *,
        target_size: tuple[int, int] | None = None,
    ) -> tuple[Image.Image, EffectiveOrientation]:
        """Bound source decoding before EXIF normalization and final fitting."""
        decode_size = (max(1, target_size[0]) * 2, max(1, target_size[1]) * 2) if target_size else 1600
        expected = str(dict(photo).get("sha256") or "")
        image = load_rgb(path, decode_size, expected_content_sha256=expected if len(expected) == 64 else None)
        effective = self._orientation_for(photo)
        if effective.rotation_degrees:
            image = image.rotate(-effective.rotation_degrees, expand=True)
        return image, effective

    def _release_orientation_metadata(self, photo_ids: list[str]) -> list[dict[str, Any]]:
        items = []
        for photo_id in photo_ids:
            photo = self.photos.get_with_path(photo_id)
            if photo is not None:
                items.append({"photo_id": photo_id, "orientation": self._orientation_for(photo).as_dict()})
        return items

    def _latest_indoor(self) -> dict[str, Any] | None:
        device_id = str(self.settings.get("render.sensor_device_id", "")).strip()
        with self.database.session() as connection:
            if device_id:
                row = connection.execute(
                    """
                    SELECT s.temperature_c,s.humidity_percent,s.recorded_at,d.name device_name
                    FROM device_power_samples s JOIN devices d ON d.id=s.device_id
                    WHERE s.device_id=?
                      AND (s.temperature_c IS NOT NULL OR s.humidity_percent IS NOT NULL)
                    ORDER BY s.recorded_at DESC,s.id DESC LIMIT 1
                    """,
                    (device_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT s.temperature_c,s.humidity_percent,s.recorded_at,d.name device_name
                    FROM device_power_samples s JOIN devices d ON d.id=s.device_id
                    WHERE s.temperature_c IS NOT NULL OR s.humidity_percent IS NOT NULL
                    ORDER BY s.recorded_at DESC,s.id DESC LIMIT 1
                    """
                ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _date_label(captured: date | None) -> str:
        return f"{captured.year}年{captured.month}月{captured.day}日" if captured else ""

    @staticmethod
    def _require_frozen_content(photo, expected_sha256: str | None) -> None:
        if expected_sha256 is not None and str(photo["sha256"] or "") != expected_sha256:
            raise ValueError("RENDER-INPUT-CHANGED 照片內容已變更；請重新預覽，避免舊文句配到新照片")

    def _footer_caption_layout(
        self, draw: ImageDraw.ImageDraw, *, font_path: Any, caption: str,
        place: str, width: int, height: int, preferred_size: int,
    ) -> tuple[str, ImageFont.FreeTypeFont, str, ImageFont.FreeTypeFont, bool]:
        """Keep the full sentence and common landmark names before abbreviating."""
        best = None
        best_score = (-1, -1)
        for place_size in range(14, 8, -1):
            place_font = ImageFont.truetype(font_path, place_size)
            place_width = draw.textlength(place, font=place_font) if place else 0
            gap = 8 if place else 0
            for size in range(preferred_size, 15, -1):
                font = ImageFont.truetype(font_path, size)
                if draw.textlength(caption, font=font) + gap + place_width <= width:
                    score = (size + place_size, size)
                    if score > best_score:
                        best_score = score
                        best = (caption, font, place, place_font, False)
                    break
        if best is not None:
            return best
        if place:
            for size in (17, 16):
                font = ImageFont.truetype(font_path, size)
                caption_box = draw.textbbox((0, 0), caption, font=font)
                for place_size in (10, 9):
                    place_font = ImageFont.truetype(font_path, place_size)
                    place_box = draw.textbbox((0, 0), place, font=place_font)
                    stacked_height = caption_box[3] - caption_box[1] + place_box[3] - place_box[1] + 1
                    if (max(caption_box[2] - caption_box[0], place_box[2] - place_box[0]) <= width
                            and stacked_height <= height - 1):
                        return caption, font, place, place_font, True
        font = ImageFont.truetype(font_path, 16)
        text = self._fit_line(draw, caption, font, width)
        remaining = max(0, int(width - draw.textlength(text, font=font) - 8))
        location = self._fit_line(draw, place, place_font, remaining)
        return text, font, location, place_font, False

    def _draw_photo_footers(
        self, canvas: Image.Image, geometry: LayoutGeometry,
        parts: dict[str, dict[str, str]], primary_id: str, secondary_id: str | None,
    ) -> None:
        draw = ImageDraw.Draw(canvas)
        fonts = self._fonts("\n".join(value for part in parts.values() for value in part.values()))
        for index, (photo_id, rect) in enumerate((
            (primary_id, geometry.primary_caption), (secondary_id, geometry.secondary_caption),
        )):
            if photo_id is None or rect is None or photo_id not in parts:
                continue
            font_path = fonts["small"].path
            part = parts[photo_id]
            photo_rect = geometry.photo_rects[index]
            single_landscape = len(geometry.photo_rects) == 1 and photo_rect.width >= photo_rect.height
            date_lines = self._pair_date_lines(part.get("date", ""))
            if single_landscape and len(date_lines) == 2:
                date_lines = ["/".join(date_lines)]
            right = float(rect.right - 8)
            if date_lines:
                preferred_date_size = 22 if single_landscape else 18
                for date_size in range(preferred_date_size, 9, -1):
                    date_font = cast(ImageFont.FreeTypeFont, ImageFont.load_default(size=date_size))
                    date_boxes = [draw.textbbox((0, 0), line, font=date_font) for line in date_lines]
                    date_height = sum(box[3] - box[1] for box in date_boxes) + len(date_lines) - 1
                    if date_height <= rect.height - 1:
                        break
                date_width = max(box[2] - box[0] for box in date_boxes)
                date_top = rect.y + (rect.height - date_height) / 2
                for line, bounds in zip(date_lines, date_boxes, strict=True):
                    draw.text((right - (bounds[2] - bounds[0]) - bounds[0], date_top - bounds[1]),
                              line, font=date_font, fill="black")
                    date_top += bounds[3] - bounds[1] + 1
                right -= date_width + 8
            available = max(1, int(right - rect.x - 8))
            text, font, location, location_font, stacked = self._footer_caption_layout(
                draw, font_path=font_path, caption=part.get("caption", ""),
                place=part.get("location", ""), width=available, height=rect.height,
                preferred_size=22 if rect.width >= 600 else 20,
            )
            if stacked:
                caption_box = draw.textbbox((0, 0), text, font=font)
                location_box = draw.textbbox((0, 0), location, font=location_font)
                caption_height = caption_box[3] - caption_box[1]
                location_height = location_box[3] - location_box[1]
                top = rect.y + (rect.height - caption_height - location_height - 1) / 2
                draw.text((rect.x + 8 - caption_box[0], top - caption_box[1]), text, font=font, fill="black")
                draw.text((rect.x + 8 - location_box[0], top + caption_height + 1 - location_box[1]),
                          location, font=location_font, fill="black")
                continue
            if location:
                draw.text((right, rect.y + rect.height / 2), location, font=location_font, fill="black", anchor="rm")
            if text:
                draw.text((rect.x + 8, rect.y + rect.height / 2), text, font=font, fill="black", anchor="lm")


    @staticmethod
    def _pair_date_lines(label: str) -> list[str]:
        match = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", label.strip())
        if match:
            return [match[1], f"{int(match[2])}/{int(match[3])}"]
        return [label.strip()] if label.strip() else []

    def _calendar(self, canvas: Image.Image, fonts, today: date, start_y: int = 75) -> None:
        draw = ImageDraw.Draw(canvas)
        weekdays = "一二三四五六日"
        column_width = 62
        left = 23
        for column, label in enumerate(weekdays):
            draw.text((left + column * column_width + 20, start_y), label, font=fonts["tiny"], fill="#59605a")
        weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(today.year, today.month)
        for row, week in enumerate(weeks):
            for column, day in enumerate(week):
                if day == 0:
                    continue
                x = left + column * column_width
                y = start_y + 28 + row * 36
                if day == today.day:
                    draw.rounded_rectangle((x + 8, y - 3, x + 47, y + 29), radius=12, fill="#d13b2f")
                    color = "white"
                else:
                    color = "#1d2822"
                draw.text((x + 17, y), str(day), font=fonts["tiny"], fill=color)

    def render_photo(
        self,
        photo_id: str,
        width: int = 480,
        height: int = 800,
        *,
        layout: str | None = None,
        crop_x: float | None = None,
        crop_y: float | None = None,
        secondary_photo_id: str | None = None,
        orientation: str | None = None,
        fit_mode: str | None = None,
        primary_caption: dict[str, Any] | None = None,
        secondary_caption: dict[str, Any] | None = None,
        device_config: dict[str, Any] | None = None,
        orientation_metadata: list[dict[str, Any]] | None = None,
        calendar_display_date: str | None = None,
        capture_date_labels: dict[str, str] | None = None,
        photo_footer_lines: dict[str, str] | None = None,
        photo_footer_parts: dict[str, dict[str, str]] | None = None,
        auto_pair_source_sizes: list[list[int]] | None = None,
        auto_pair_spacing: str = "tight",
        expected_primary_sha256: str | None = None,
        expected_secondary_sha256: str | None = None,
    ) -> Image.Image:
        photo = self.ensure_photo_features(photo_id)
        self._require_frozen_content(photo, expected_primary_sha256)
        path = safe_join(Path(photo["root_path"]), photo["relative_path"], decode_url=False)
        location = self.location_name(photo)
        captured = self._captured_date(photo["captured_at"])
        show_date = bool(self.settings.get("render.show_capture_date", True))
        date_label = self._date_label(captured) if show_date else ""
        device_config = device_config or {}
        layout_key = layout or str(
            device_config.get("layout_mode") or self.settings.get("render.layout", "auto_photo")
        )
        if layout_key not in LAYOUTS:
            raise ValueError("RENDER-005 不支援的相框版型")
        if layout_key == "auto_photo":
            plan = self.resolve_render_plan(
                photo_id, layout=layout_key, orientation=orientation,
                secondary_photo_id=secondary_photo_id, crop_x=crop_x, crop_y=crop_y,
                fit_mode=fit_mode, primary_caption=primary_caption,
                secondary_caption=secondary_caption, device_config=device_config,
            )
            return self.render_photo(
                photo_id, width, height, layout=str(plan["layout"]),
                crop_x=crop_x, crop_y=crop_y, secondary_photo_id=plan["secondary_photo_id"],
                orientation=str(plan["orientation"]), fit_mode=str(plan["fit_mode"]),
                primary_caption=plan["primary_caption"], secondary_caption=plan.get("secondary_caption"),
                device_config=device_config, orientation_metadata=orientation_metadata,
                calendar_display_date=calendar_display_date,
                capture_date_labels=plan.get("capture_date_labels"),
                photo_footer_lines=plan.get("photo_footer_lines"),
                photo_footer_parts=plan.get("photo_footer_parts"),
                auto_pair_source_sizes=plan.get("auto_pair_source_sizes"),
                expected_primary_sha256=expected_primary_sha256 or plan.get("primary_sha256"),
                expected_secondary_sha256=expected_secondary_sha256 or plan.get("secondary_sha256"),
            )
        # Pair-caption rendering reads its frozen per-photo records below;
        # avoid an unrelated caption query that could observe newer analysis.
        if layout_key in {"photo_pair", "photo_pair_caption"} and (
            not secondary_photo_id or secondary_photo_id == photo_id
        ):
            layout_key = "photo_info"
            secondary_photo_id = None
        caption = ("" if layout_key in {"photo_pair", "photo_pair_caption"} else
                   str(primary_caption["text"]) if primary_caption is not None else self._caption(photo_id))
        adaptive_requested = layout_key == "adaptive_memory"
        orientation_key = orientation or str(
            device_config.get("frame_orientation")
            or self.settings.get("render.frame_orientation", "landscape")
        )
        if orientation_key not in FRAME_ORIENTATIONS:
            raise ValueError("RENDER-005 不支援的相框方向")
        fit_mode_key = fit_mode or str(
            device_config.get("fit_mode") or self.settings.get("render.fit_mode", "cover")
        )
        if fit_mode_key not in FIT_MODES:
            raise ValueError("RENDER-005 不支援的照片縮放方式")
        if adaptive_requested:
            # Adaptive memory deliberately owns its composition and keeps
            # mismatched source orientations complete inside each slot.
            fit_mode_key = "contain"
        effective_orientation = "portrait" if layout_key in PORTRAIT_ONLY_LAYOUTS else orientation_key
        normalized_dimensions = resolve_layout_geometry(
            layout_key, effective_orientation, width, height
        )
        frame_width, frame_height = (
            normalized_dimensions.canvas_width,
            normalized_dimensions.canvas_height,
        )

        def finish(canvas: Image.Image) -> Image.Image:
            return self._physical_frame(canvas, effective_orientation)

        source, orientation_info = self._load_oriented_photo(
            photo, path, target_size=(frame_width, frame_height)
        )
        if orientation_metadata is not None:
            orientation_metadata.append({"photo_id": photo_id, "orientation": orientation_info.as_dict()})
        with source:
            if layout_key == "adaptive_memory":
                source_orientation = photo_orientation(source.size)
                if source_orientation in {"square", effective_orientation}:
                    layout_key = "photo_info"
                else:
                    primary = dict(photo)
                    primary["id"] = photo_id
                    second_row = None
                    if secondary_photo_id:
                        requested = (self.candidates.get_local(secondary_photo_id)
                                     if content_mode(self.settings) == "photo_only"
                                     else self.candidates.get(secondary_photo_id))
                        if requested is not None and pair_score(
                            primary,
                            requested,
                            desired_orientation=pair_orientation(effective_orientation),
                        ) is not None:
                            second_row = requested
                        else:
                            raise ValueError(
                                "RENDER-005 Adaptive Memory 第二張照片不符合安全方向契約"
                            )
                    else:
                        second_row = self._select_adaptive_pair_candidate(
                            primary, frame_orientation=effective_orientation
                        )
                    if second_row is None:
                        layout_key = "photo_info"
                    else:
                        self._require_frozen_content(second_row, expected_secondary_sha256)
                        today = self._today()
                        caption_records = self._caption_records([photo, second_row], today)
                        first_record = self._bound_caption_record(
                            primary_caption or caption_records[photo_id], photo_id
                        )
                        second_record = self._bound_caption_record(
                            secondary_caption or caption_records[str(second_row["id"])],
                            str(second_row["id"]),
                        )
                        self._fonts(
                            "\n".join(
                                str(record.get(key) or "")
                                for record in (first_record, second_record)
                                for key in ("text", "capture_date_label")
                            )
                        )
                        canvas = Image.new("RGB", (frame_width, frame_height), "white")
                        pair_geometry = resolve_adaptive_pair_geometry(
                            effective_orientation, frame_width, frame_height
                        )
                        primary_rect = _required_rect(pair_geometry.primary_photo, "primary_photo")
                        secondary_rect = _required_rect(
                            pair_geometry.secondary_photo, "secondary_photo"
                        )
                        primary_caption_rect = _required_rect(
                            pair_geometry.primary_caption, "primary_caption"
                        )
                        secondary_caption_rect = _required_rect(
                            pair_geometry.secondary_caption, "secondary_caption"
                        )
                        canvas.paste(
                            self._fit_photo(
                                source,
                                photo,
                                (primary_rect.width, primary_rect.height),
                                crop_x,
                                crop_y,
                                fit_mode_key,
                            ),
                            (primary_rect.x, primary_rect.y),
                        )
                        second_path = safe_join(Path(second_row["root_path"]), second_row["relative_path"], decode_url=False)
                        second_source, second_orientation = self._load_oriented_photo(
                            second_row,
                            second_path,
                            target_size=(secondary_rect.width, secondary_rect.height),
                        )
                        if orientation_metadata is not None:
                            orientation_metadata.append(
                                {
                                    "photo_id": str(second_row["id"]),
                                    "orientation": second_orientation.as_dict(),
                                }
                            )
                        with second_source:
                            canvas.paste(
                                self._fit_photo(
                                    second_source,
                                    second_row,
                                    (secondary_rect.width, secondary_rect.height),
                                    second_row["crop_manual_x"],
                                    second_row["crop_manual_y"],
                                    fit_mode_key,
                                ),
                                (secondary_rect.x, secondary_rect.y),
                            )
                        captions_are_left = effective_orientation == "landscape"
                        self._draw_adaptive_pair_caption(
                            canvas,
                            first_record,
                            primary_caption_rect,
                            left_side=captions_are_left,
                        )
                        self._draw_adaptive_pair_caption(
                            canvas,
                            second_record,
                            secondary_caption_rect,
                            left_side=captions_are_left,
                        )
                        return finish(canvas)
            geometry = resolve_layout_geometry(
                layout_key, effective_orientation, frame_width, frame_height
            )
            footer_lines = photo_footer_lines if photo_footer_lines is not None else capture_date_labels
            footer_parts = photo_footer_parts
            if footer_parts is None and footer_lines:
                records = [primary_caption or self._caption_record(photo, self._today()), secondary_caption]
                footer_parts = {
                    str(record["photo_id"]): {
                        "caption": str(record.get("text") or ""),
                        "date": (capture_date_labels or {}).get(str(record["photo_id"]), ""),
                    }
                    for record in records if record is not None
                }
            if footer_lines:
                geometry = with_photo_date_footers(geometry)
            compact_pair = (
                auto_pair_source_sizes is not None
                and layout_key == "photo_pair" and effective_orientation == "landscape"
            )
            if compact_pair:
                if auto_pair_spacing not in {"tight", "legacy"}:
                    raise ValueError("RENDER-005 自動雙照片留白規則無效")
                if auto_pair_spacing == "tight":
                    fit_mode_key = "cover"
                assert auto_pair_source_sizes is not None
                if len(auto_pair_source_sizes) != 2 or any(len(size) != 2 for size in auto_pair_source_sizes):
                    raise ValueError("RENDER-005 自動雙照片尺寸無效")
                geometry = resolve_compact_pair_geometry(
                    (
                        (auto_pair_source_sizes[0][0], auto_pair_source_sizes[0][1]),
                        (auto_pair_source_sizes[1][0], auto_pair_source_sizes[1][1]),
                    ),
                    compact_spacing=auto_pair_spacing == "tight",
                )
            if layout_key == "full":
                photo_rect = _required_rect(geometry.primary_photo, "primary_photo")
                fitted = self._fit_photo(
                    source, photo, (photo_rect.width, photo_rect.height), crop_x, crop_y, fit_mode_key,
                )
                if not footer_lines:
                    return finish(fitted)
                canvas = Image.new("RGB", (frame_width, frame_height), "white")
                canvas.paste(fitted, (photo_rect.x, photo_rect.y))
                self._draw_photo_footers(canvas, geometry, footer_parts or {}, photo_id, None)
                return finish(canvas)

            today = date.fromisoformat(calendar_display_date) if calendar_display_date else self._today()
            weather = self.weather.current() if self.weather and layout_key == "weather_sensor" else None
            indoor = self._latest_indoor() if layout_key == "weather_sensor" else None
            weather_location = str(self.settings.get("render.weather_location_name", "所在地"))
            text_parts = [
                caption,
                location,
                date_label,
                f"{today.month}月{today.day}日",
                "星期一二三四五六日",
            ]
            if adaptive_requested:
                text_parts.extend(["這一天留下了一個值得記住的片段。", "這一天留下了兩個值得記住的片段。"])
            if layout_key in {"photo_pair", "photo_pair_caption"}:
                if not secondary_photo_id:
                    raise ValueError("RENDER-005 雙照片各自一句話需要第二張照片")
                second_for_caption = self.photos.get_with_path(secondary_photo_id)
                if second_for_caption is None:
                    raise ValueError("RENDER-005 第二張照片不存在")
                first_record = self._bound_caption_record(
                    primary_caption or self._caption_record(photo, today), photo_id
                )
                second_record = self._bound_caption_record(
                    secondary_caption or self._caption_record(second_for_caption, today), secondary_photo_id
                )
                # Both rendered caption regions are part of the font contract.
                # Prefixes make a coverage failure actionable without changing
                # the pixels rendered into either region.
                text_parts.extend(
                    [
                        f"Caption A：{first_record['text']}",
                        f"Caption B：{second_record['text']}",
                        str(first_record.get("capture_date_label") or ""),
                        str(second_record.get("capture_date_label") or ""),
                    ]
                )
            if weather:
                text_parts.extend(
                    [str(weather.get("condition", "")), weather_location, "室外室內最高最低溫溼度"]
                )
            if indoor:
                text_parts.extend([str(indoor.get("device_name", "")), "室內溫度濕度"])
            fonts = self._fonts("\n".join(part for part in text_parts if part))
            # 資訊區使用真正的面板白色，避免米白經抖動後變成彩色雜點。
            canvas = Image.new("RGB", (frame_width, frame_height), "white")
            draw = ImageDraw.Draw(canvas)

            if layout_key in {"photo_pair", "photo_pair_caption"}:
                if not secondary_photo_id:
                    raise ValueError("RENDER-005 雙照片各自一句話需要第二張照片")
                second_photo = self.ensure_photo_features(secondary_photo_id)
                self._require_frozen_content(second_photo, expected_secondary_sha256)
                second_path = safe_join(Path(second_photo["root_path"]), second_photo["relative_path"], decode_url=False)
                second_source, second_orientation = self._load_oriented_photo(
                    second_photo, second_path, target_size=(frame_width, frame_height)
                )
                if orientation_metadata is not None:
                    orientation_metadata.append(
                        {"photo_id": secondary_photo_id, "orientation": second_orientation.as_dict()}
                    )
                first_caption = self._bound_caption_record(
                    primary_caption or self._caption_record(photo, today), photo_id
                )
                second_caption = self._bound_caption_record(
                    secondary_caption or self._caption_record(second_photo, today), secondary_photo_id
                )
                primary_rect = _required_rect(geometry.primary_photo, "primary_photo")
                secondary_rect = _required_rect(geometry.secondary_photo, "secondary_photo")
                primary_caption_rect = _required_rect(
                    geometry.primary_caption, "primary_caption"
                )
                secondary_caption_rect = _required_rect(
                    geometry.secondary_caption, "secondary_caption"
                )
                image_size = (primary_rect.width, primary_rect.height)
                second_image_size = (secondary_rect.width, secondary_rect.height)
                positions = (
                    (primary_rect.x, primary_rect.y),
                    (secondary_rect.x, secondary_rect.y),
                )
                caption_boxes = (
                    primary_caption_rect,
                    secondary_caption_rect,
                )
                first_fitted = (
                    self._fit_compact_pair_photo(
                        source, image_size, fit_mode=fit_mode_key,
                    ) if compact_pair else
                    self._fit_photo(source, photo, image_size, crop_x, crop_y, fit_mode_key)
                )
                try:
                    canvas.paste(first_fitted, positions[0])
                finally:
                    first_fitted.close()
                with second_source:
                    second_fitted = (
                        self._fit_compact_pair_photo(
                            second_source, second_image_size, fit_mode=fit_mode_key,
                        ) if compact_pair else self._fit_photo(
                            second_source,
                            second_photo,
                            second_image_size,
                            second_photo["crop_manual_x"],
                            second_photo["crop_manual_y"],
                            fit_mode_key,
                        )
                    )
                    try:
                        canvas.paste(second_fitted, positions[1])
                    finally:
                        second_fitted.close()
                if compact_pair:
                    self._draw_compact_pair_captions(
                        canvas, geometry, (first_caption, second_caption), footer_parts or {}
                    )
                elif footer_lines:
                    self._draw_photo_footers(
                        canvas, geometry, footer_parts or {}, photo_id, secondary_photo_id
                    )
                else:
                    for record, box in ((first_caption, caption_boxes[0]), (second_caption, caption_boxes[1])):
                        self._draw_adaptive_pair_caption(canvas, record, box, left_side=False)
                return finish(canvas)

            if layout_key == "postcard":
                photo_rect = _required_rect(geometry.primary_photo, "primary_photo")
                info_rect = geometry.info[0]
                photo_size = (photo_rect.width, photo_rect.height)
                fitted = self._fit_photo(source, photo, photo_size, crop_x, crop_y, fit_mode_key)
                canvas.paste(fitted, (photo_rect.x, photo_rect.y))
                draw.rectangle(
                    (
                        photo_rect.x - 1,
                        photo_rect.y - 1,
                        photo_rect.right,
                        photo_rect.bottom + 1,
                    ),
                    outline="#b9afa0",
                    width=2,
                )
                if caption:
                    caption_x, caption_top, caption_bottom, caption_width = _postcard_caption_bounds(
                        info_rect
                    )
                    self._draw_footer_caption(
                        draw,
                        caption,
                        x=caption_x,
                        top=caption_top,
                        bottom=caption_bottom,
                        width=caption_width,
                        fill="#1b241f",
                    )
                meta = "・".join(value for value in (date_label, location) if value)
                draw.text(
                    (info_rect.x + 4, info_rect.bottom - 42),
                    self._fit_line(draw, meta, fonts["small"], frame_width - 56),
                    font=fonts["small"],
                    fill="#59605a",
                )
                return finish(canvas)

            if layout_key == "photo_info":
                photo_rect = _required_rect(geometry.primary_photo, "primary_photo")
                info_rect = geometry.info[0]
                fitted = self._fit_photo(
                    source,
                    photo,
                    (photo_rect.width, photo_rect.height),
                    crop_x,
                    crop_y,
                    fit_mode_key,
                )
                canvas.paste(fitted, (photo_rect.x, photo_rect.y))
                draw.rectangle(
                    (info_rect.x, info_rect.y, info_rect.right, info_rect.bottom), fill="white"
                )
                draw.line(
                    (info_rect.x + 20, info_rect.y + 4, info_rect.right - 20, info_rect.y + 4),
                    fill="black",
                    width=2,
                )
                footer_caption = caption or ("這一天留下了一個值得記住的片段。" if adaptive_requested else "")
                if footer_caption:
                    self._draw_footer_caption(
                        draw,
                        footer_caption,
                        x=info_rect.x + 22,
                        top=info_rect.y + 12,
                        bottom=info_rect.bottom - 38,
                        width=info_rect.width - 44,
                    )
                meta = "・".join(value for value in (date_label, location) if value)
                draw.text(
                    (info_rect.x + 22, info_rect.bottom - 32),
                    self._fit_line(draw, meta, fonts["meta"], info_rect.width - 44),
                    font=fonts["meta"],
                    fill="black",
                )
                return finish(canvas)

            if layout_key == "calendar":
                draw.text((24, 16), f"{today.year}年 {today.month}月", font=fonts["large"], fill="#17221c")
                draw.text((372, 25), f"{today.day}日", font=fonts["body"], fill="#d13b2f")
                self._calendar(canvas, fonts, today)
                photo_rect = _required_rect(geometry.primary_photo, "primary_photo")
                fitted = self._fit_photo(
                    source, photo, (photo_rect.width, photo_rect.height), crop_x, crop_y, fit_mode_key
                )
                canvas.paste(fitted, (photo_rect.x, photo_rect.y))
                meta = "・".join(value for value in (caption, date_label, location) if value)
                caption_rect = _required_rect(geometry.primary_caption, "primary_caption")
                metadata_x, metadata_y = _calendar_metadata_origin(caption_rect)
                draw.text(
                    (metadata_x, metadata_y),
                    self._fit_line(draw, meta, fonts["small"], caption_rect.width),
                    font=fonts["small"],
                    fill="#354039",
                )
                return finish(canvas)

            photo_rect = _required_rect(geometry.primary_photo, "primary_photo")
            fitted = self._fit_photo(
                source, photo, (photo_rect.width, photo_rect.height), crop_x, crop_y, fit_mode_key
            )
            canvas.paste(fitted, (photo_rect.x, photo_rect.y))
            draw.line(
                (20, photo_rect.bottom + 15, frame_width - 20, photo_rect.bottom + 15),
                fill="#c9c1b2",
                width=2,
            )
            if weather and weather.get("available"):
                outside = f"{weather_location}｜{weather['condition']}  {weather['temperature_c']:.0f}度"
                range_text = f"今日 {weather['minimum_c']:.0f}–{weather['maximum_c']:.0f}度  溼度 {weather['humidity_percent']:.0f}%"
            elif weather:
                outside = str(weather.get("condition", "天氣暫時無法取得"))
                range_text = "照片仍可正常顯示"
            else:
                outside = "天氣功能尚未啟用"
                range_text = "請至 Web 設定天氣位置"
            info_rect = geometry.info[0]
            draw.text(
                (22, info_rect.y + 37),
                self._fit_line(draw, outside, fonts["large"], frame_width - 44),
                font=fonts["large"],
                fill="#17221c",
            )
            draw.text((24, info_rect.y + 91), range_text, font=fonts["small"], fill="#4e5a52")
            if indoor:
                temperature = indoor.get("temperature_c")
                humidity = indoor.get("humidity_percent")
                values = []
                if temperature is not None:
                    values.append(f"{float(temperature):.1f}度")
                if humidity is not None:
                    values.append(f"{float(humidity):.0f}%")
                indoor_text = f"室內｜{indoor['device_name']}  " + "  ".join(values)
            else:
                indoor_text = "室內｜尚無 PhotoPainter 溫溼度回報"
            draw.text(
                (24, info_rect.y + 135),
                self._fit_line(draw, indoor_text, fonts["body"], frame_width - 48),
                font=fonts["body"],
                fill="#1f4f70",
            )
            meta = "・".join(value for value in (date_label, location, caption) if value)
            caption_rect = _required_rect(geometry.primary_caption, "primary_caption")
            metadata_x, metadata_y = _weather_metadata_origin(caption_rect)
            draw.text(
                (metadata_x, metadata_y),
                self._fit_line(draw, meta, fonts["small"], frame_width - 48),
                font=fonts["small"],
                fill="#4e5a52",
            )
            return finish(canvas)

    def _auto_photo_plans(
        self, photo_ids: list[str], quantity: int, *,
        device_config: dict[str, Any] | None = None, profile: str | None = None,
        selection_run_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        device = device_config or {}
        orientation = str(device.get("frame_orientation") or self.settings.get("render.frame_orientation", "landscape"))
        rows = [dict(self.ensure_photo_features(photo_id)) for photo_id in dict.fromkeys(photo_ids)]
        priorities = DisplayHistoryRepository(self.database).selection_priorities(selection_run_ids or [], photo_ids)
        for row in rows:
            row.update(priorities.get(str(row["id"]), {}))
        groups = select_auto_photo_frames(rows, frame_orientation=orientation, count=quantity)
        if not groups:
            raise InsufficientPhotoContentError("RENDER-005 沒有可組成完整畫面的照片；請補充方向相符且不重複的照片")
        return [
            self.resolve_render_plan(
                str(group[0]["id"]), layout="full" if len(group) == 1 else "photo_pair",
                secondary_photo_id=str(group[1]["id"]) if len(group) == 2 else None,
                device_config={**device, "_auto_photo": True}, profile=profile,
            )
            for group in groups
        ]

    def preview_virtual_display(
        self,
        photo_ids: list[str],
        profile_key: str,
        quantity: int,
        store: VirtualPreviewStore,
    ) -> dict:
        if not photo_ids:
            raise InsufficientPhotoContentError("沒有可顯示的照片")
        return self.publish(
            photo_ids, "virtual-display", profile_keys=[profile_key],
            quantity_override=quantity, _virtual_preview=store,
        )

    def publish(
        self,
        photo_ids: list[str],
        created_by: str,
        profile_keys: list[str] | None = None,
        history: dict[str, str] | None = None,
        device_ids: list[str] | None = None,
        quantity_override: int | None = None,
        device_configs: dict[str, dict[str, Any]] | None = None,
        activate_pointers: bool = True,
        assign_device_releases: bool = True,
        selection_run_ids: list[str] | None = None,
        target_date: date | None = None,
        display_date: date | None = None,
        *,
        _virtual_preview: VirtualPreviewStore | None = None,
    ) -> dict:
        if _virtual_preview is not None and (not photo_ids or device_ids or history or selection_run_ids):
            raise ValueError("虛擬測試只能預覽指定照片，不能指派裝置或記錄正式發布")
        publish_started = time.monotonic()
        selection_run_ids = list(selection_run_ids or [])
        log_event(
            LOGGER,
            logging.INFO,
            "Render publish started",
            event="render_publish_started",
            operation="render_publish",
            details={
                "requested_photo_count": len(photo_ids),
                "profile_count": len(profile_keys or []),
                "device_count": len(device_ids or []),
            },
        )
        if quantity_override is None:
            quantity = int(self.settings.get("render.quantity", 5))
        else:
            if type(quantity_override) is not int or not 1 <= quantity_override <= 50:
                raise ValueError("RENDER-001 quantity_override 必須介於 1 到 50")
            quantity = quantity_override
        layout_key = str(self.settings.get("render.layout", "auto_photo"))
        unique_device_ids = list(dict.fromkeys(str(value) for value in (device_ids or []) if str(value)))
        selection_devices = unique_device_ids if device_ids is not None else list(self._selection_devices.get())
        effective_devices: dict[str, dict[str, Any]] = {}
        if unique_device_ids:
            placeholders = ",".join("?" for _ in unique_device_ids)
            with self.database.session() as connection:
                devices = connection.execute(
                    f"SELECT * FROM devices WHERE enabled=1 AND id IN ({placeholders})",  # noqa: S608 -- bound device IDs
                    unique_device_ids,
                ).fetchall()
            by_id = {str(row["id"]): dict(row) for row in devices}
            missing = [device_id for device_id in unique_device_ids if device_id not in by_id]
            if missing:
                raise ValueError("DISPLAY-004 指定裝置不存在或已停用")
            effective_devices = {identifier: {**by_id[identifier], **((device_configs or {}).get(identifier) or {})}
                                 for identifier in unique_device_ids}
        layouts = [str(device.get("layout_mode") or layout_key) for device in effective_devices.values()] or [layout_key]
        source_limit = quantity * (2 if any(value in {"photo_pair", "photo_pair_caption", "auto_photo"} for value in layouts) else 1)
        auto_orientations = {
            str(device.get("frame_orientation") or self.settings.get("render.frame_orientation", "landscape"))
            for device in effective_devices.values()
            if str(device.get("layout_mode") or layout_key) == "auto_photo"
        }
        if not effective_devices and layout_key == "auto_photo":
            auto_orientations.add(str(self.settings.get("render.frame_orientation", "landscape")))
        selected = list(dict.fromkeys(photo_ids)) if auto_orientations else photo_ids[:source_limit]
        selection_target = target_date or (
            date.fromisoformat(str(history["history_date"])) if history and history.get("history_date") else self._today()
        )
        if not selected:
            if auto_orientations:
                proposed = [
                    row
                    for orientation in sorted(auto_orientations)
                    for row in self.select_auto_photo_candidates(
                        quantity, frame_orientation=orientation, target_date=selection_target, record_history=True,
                        device_ids=selection_devices,
                    )
                ]
            else:
                proposed = self.select_candidates_details(source_limit, target_date=selection_target, paired_sources=source_limit > quantity,
                                                          record_history=True, device_ids=selection_devices)
            selected = list(dict.fromkeys(str(row["id"]) for row in proposed))
            selection_run_ids.extend(str(row["selection_run_id"]) for row in proposed if row.get("selection_run_id"))
        # 明確指定與自動選片都必須在發布前重新驗證；不得使用過期候選或遺失來源契約。
        required = self.candidates.require_for_execution_mode(
            selected,
            execution_mode(self.settings),
            content_mode=content_mode(self.settings),
        )
        selected = [str(row["id"]) for row in required]
        with self.database.session() as connection:
            skipped = connection.execute(
                "SELECT 1 FROM photo_feedback WHERE photo_id IN (SELECT value FROM json_each(?)) "
                "AND feedback_type='SKIP_TEMPORARILY' AND (expires_at IS NULL OR julianday(expires_at)>julianday(?)) "
                "AND (device_id IS NULL OR device_id IN (SELECT value FROM json_each(?))) LIMIT 1",
                (json.dumps(selected), datetime.now(timezone.utc).isoformat(), json.dumps(selection_devices)),
            ).fetchone()
        if skipped:
            raise ValueError("RENDER-001 發布照片包含目標裝置暫時略過的照片，請重新選圖")
        def final_sources(compositions):
            rows = self.candidates.require_for_execution_mode(
                self._render_plan_photo_ids(compositions), execution_mode(self.settings),
                content_mode=content_mode(self.settings),
            )
            return {str(row["id"]): str(row["eligibility_source"]) for row in rows}

        if not selection_run_ids and _virtual_preview is None:
            selection_run_ids = [DisplayHistoryRepository(self.database).record_selection(
                target=selection_target, candidates=required, selected=required, method="manual",
                context={"layout": layout_key},
            )]
        if unique_device_ids:
            manifests = []
            assignments: dict[str, str] = {}
            release_photo_ids: list[str] = []
            try:
                for device_id in unique_device_ids:
                    device = effective_devices[device_id]
                    effective_layout = str(device.get("layout_mode") or layout_key)
                    profile_key = str(device["panel_profile"])
                    if profile_key not in DISPLAY_PROFILES:
                        raise ValueError("RENDER-003 發布包含不支援的顯示 Profile")
                    device_orientation_metadata: list[dict[str, Any]] = []
                    if effective_layout == "auto_photo":
                        composition_plans = self._auto_photo_plans(
                            selected, quantity, device_config=device, profile=profile_key,
                            selection_run_ids=selection_run_ids,
                        )
                    elif effective_layout in {"photo_pair", "photo_pair_caption"}:
                        composition_plans = [
                            self.resolve_render_plan(
                                selected[index],
                                layout=effective_layout,
                                secondary_photo_id=selected[index + 1] if index + 1 < len(selected) else None,
                                device_config=device,
                                profile=profile_key,
                            )
                            for index in range(0, min(len(selected), quantity * 2), 2)
                        ]
                    else:
                        composition_plans = [
                            self.resolve_render_plan(photo_id, layout=effective_layout, device_config=device,
                                                     profile=profile_key, selection_target_date=selection_target, display_date=display_date)
                            for photo_id in selected[:quantity]
                        ]
                    eligibility_sources = final_sources(composition_plans)
                    for plan in composition_plans:
                        plan["primary_eligibility_source"] = eligibility_sources.get(
                            str(plan["primary_photo_id"])
                        )
                        plan["secondary_eligibility_source"] = (
                            eligibility_sources.get(str(plan["secondary_photo_id"]))
                            if plan.get("secondary_photo_id")
                            else None
                        )
                    release_photo_ids.extend(self._render_plan_photo_ids(composition_plans))
                    dither_plan = self.resolve_effective_dither(
                        self._render_plan_rows(composition_plans), device_config=device
                    )
                    color_distance = str(self.settings.get("render.color_distance", "oklab"))
                    dither_strength = float(self.settings.get("render.dither_strength", 1.0))
                    manifest_plans = self._manifest_render_plans(
                        composition_plans,
                        profile_key=profile_key,
                        dither_plan=dither_plan,
                        color_distance=color_distance,
                        dither_strength=dither_strength,
                    )
                    images = [
                        (
                            "+".join(
                                photo_id
                                for photo_id in (plan["primary_photo_id"], plan["secondary_photo_id"])
                                if photo_id
                            ),
                            self._render_plan_image(
                                plan,
                                device_config=device,
                                orientation_metadata=device_orientation_metadata,
                            ),
                        )
                        for plan in composition_plans
                    ]
                    manifest = self.publisher.publish(
                        images,
                        profile_key=profile_key,
                        dither=str(dither_plan["effective_dither"]),
                        color_distance=color_distance,
                        dither_strength=dither_strength,
                        orientation=self._check_composition(composition_plans, [device_id]),
                        activate=False,
                        metadata={
                            "device_id": device_id,
                            "layout_mode": device.get("layout_mode") or layout_key,
                            "aggregation_scope": "release",
                            "content_mode": content_mode(self.settings),
                            "render_plans": manifest_plans,
                            "quantization_plan": self._quantization_metadata(
                                profile_key,
                                dither_plan,
                                color_distance=color_distance,
                                dither_strength=dither_strength,
                            ),
                            "photo_orientations": device_orientation_metadata,
                            **dither_plan,
                        },
                    )
                    manifests.append(manifest)
                    assignments[device_id] = str(manifest["release_id"])
            except Exception:
                if _virtual_preview is None:
                    for staged in manifests:
                        try:
                            self.publisher.mark_orphan(str(staged["release_id"]), "group_stage_failed")
                        except OSError:
                            pass  # Preserve the original staging failure.
                raise
            published = self.release_coordinator.publish(
                manifests,
                created_by=created_by,
                photo_ids=list(dict.fromkeys(release_photo_ids)),
                history=history,
                device_assignments=assignments if assign_device_releases else None,
                activate_pointers=activate_pointers,
                selection_run_ids=selection_run_ids,
            )
            self._record_production_trace(list(dict.fromkeys(release_photo_ids)), published, layout_key, selection_run_ids=selection_run_ids)
            log_event(
                LOGGER,
                logging.INFO,
                "Render publish completed",
                event="render_publish_completed",
                operation="render_publish",
                duration_ms=int((time.monotonic() - publish_started) * 1000),
                details={"release_count": len(published), "device_count": len(assignments)},
            )
            return {"releases": published, "device_releases": assignments}
        release_orientation_metadata: list[dict[str, Any]] = []
        if layout_key == "auto_photo":
            plans = self._auto_photo_plans(selected, quantity, selection_run_ids=selection_run_ids)
        elif layout_key in {"photo_pair", "photo_pair_caption"}:
            plans = []
            for index in range(0, len(selected), 2):
                primary_id = selected[index]
                secondary_id = selected[index + 1] if index + 1 < len(selected) else None
                plans.append(
                    self.resolve_render_plan(
                        primary_id,
                        layout=layout_key if secondary_id else "photo_info",
                        secondary_photo_id=secondary_id,
                    )
                )
        else:
            plans = [self.resolve_render_plan(photo_id, selection_target_date=selection_target, display_date=display_date) for photo_id in selected]
        eligibility_sources = final_sources(plans)
        for plan in plans:
            plan["primary_eligibility_source"] = eligibility_sources.get(str(plan["primary_photo_id"]))
            plan["secondary_eligibility_source"] = (
                eligibility_sources.get(str(plan["secondary_photo_id"]))
                if plan.get("secondary_photo_id")
                else None
            )
        release_photo_ids = self._render_plan_photo_ids(plans)
        images = [
            (
                "+".join(
                    photo_id
                    for photo_id in (plan["primary_photo_id"], plan["secondary_photo_id"])
                    if photo_id
                ),
                self._render_plan_image(plan, orientation_metadata=release_orientation_metadata),
            )
            for plan in plans
        ]
        selected_profiles = profile_keys or [str(self.settings.get("render.profile", DEFAULT_RENDER_PROFILE))]
        selected_profiles = list(dict.fromkeys(selected_profiles))
        if not selected_profiles or any(key not in DISPLAY_PROFILES for key in selected_profiles):
            raise ValueError("RENDER-003 發布包含不支援的顯示 Profile")
        dither_plan = self.resolve_effective_dither(self._render_plan_rows(plans))
        dither = str(dither_plan["effective_dither"])
        color_distance = str(self.settings.get("render.color_distance", "oklab"))
        dither_strength = float(self.settings.get("render.dither_strength", 1.0))
        release_orientation = self._check_composition(plans, selection_devices)
        manifests = []
        stage = _virtual_preview.stage if _virtual_preview is not None else self._stage_formal_release
        try:
            for profile_key in selected_profiles:
                manifest_plans = self._manifest_render_plans(
                    plans,
                    profile_key=profile_key,
                    dither_plan=dither_plan,
                    color_distance=color_distance,
                    dither_strength=dither_strength,
                )
                manifest = stage(
                    images,
                    profile_key=profile_key,
                    dither=dither,
                    color_distance=color_distance,
                    dither_strength=dither_strength,
                    orientation=release_orientation,
                    metadata={
                        "aggregation_scope": "release",
                        "content_mode": content_mode(self.settings),
                        "render_plans": manifest_plans,
                        "quantization_plan": self._quantization_metadata(
                            profile_key,
                            dither_plan,
                            color_distance=color_distance,
                            dither_strength=dither_strength,
                        ),
                        "photo_orientations": release_orientation_metadata,
                        **dither_plan,
                    },
                )
                manifests.append(manifest)
        except Exception:
            if _virtual_preview is None:
                for staged in manifests:
                    try:
                        self.publisher.mark_orphan(str(staged["release_id"]), "group_stage_failed")
                    except OSError:
                        pass  # Preserve the original staging failure.
            raise
        if _virtual_preview is not None:
            return manifests[0] if len(manifests) == 1 else {"releases": manifests}
        published = self.release_coordinator.publish(
            manifests,
            created_by=created_by,
            photo_ids=release_photo_ids,
            history=history,
            selection_run_ids=selection_run_ids,
        )
        self._record_production_trace(release_photo_ids, published, layout_key, selection_run_ids=selection_run_ids)
        log_event(
            LOGGER,
            logging.INFO,
            "Render publish completed",
            event="render_publish_completed",
            operation="render_publish",
            duration_ms=int((time.monotonic() - publish_started) * 1000),
            details={"release_count": len(published), "photo_count": len(release_photo_ids)},
        )
        return published[0] if len(published) == 1 else {"releases": published}

    def _stage_formal_release(self, images, **kwargs) -> dict:
        return self.publisher.publish(images, **kwargs, activate=False)

    def _record_production_trace(self, photo_ids, releases, layout, *, selection_run_ids=None) -> None:
        try:
            self._record_production_trace_detail(photo_ids, releases, layout, selection_run_ids=selection_run_ids)
        except Exception as exc:
            LOGGER.warning("Release 已發布，附加 trace 待補：%s", type(exc).__name__)
            for release in releases:
                release["trace_status"] = "pending"

    def _record_production_trace_detail(
        self, photo_ids: list[str], releases: list[dict[str, Any]], layout: str, *, selection_run_ids=None
    ) -> None:
        if self.resilience is None:
            return
        candidates: list[dict[str, Any]] = []
        total_candidates = 0
        methods = {}
        run_ids = list(dict.fromkeys(selection_run_ids or []))
        history = DisplayHistoryRepository(self.database)
        for run_id in run_ids:
            detail = history.detail(run_id)
            if detail is None:
                continue
            methods[run_id] = detail["method"]
            total_candidates += int(detail["candidate_count"])
            if len(candidates) < 50:
                candidates.extend({"photo_id": row["photo_id"], "selected": bool(row["selected"]),
                                   "combined_score": row["score"], "base_score": row["score"],
                                   "adjusted_score": row["score"], "score_components": row["snapshot"]}
                                  for row in detail["candidates"][:50-len(candidates)])
        for release in releases:
            options = release.get("render_options") or {}
            plans = options.get("render_plans") or []
            release_id = str(release.get("release_id") or release.get("id") or "")
            for index, plan in enumerate(plans):
                actual_layout = str(plan["layout"])
                algorithm = self.resilience.algorithm_version(
                    name="render_selection", version="v1", configuration={"layout": actual_layout},
                    renderer="server", layout=actual_layout, pairing="v1", scoring="v1",
                )
                actual_ids = {plan["primary_photo_id"], plan.get("secondary_photo_id")}
                trace = self.resilience.create_trace(
                    execution_mode="production", algorithm_version_id=algorithm,
                    primary_photo_id=plan["primary_photo_id"], secondary_photo_id=plan.get("secondary_photo_id"),
                    device_id=options.get("device_id"), layout_mode=actual_layout, fit_mode=plan.get("fit_mode"),
                    candidates=[dict(c, selected=c["photo_id"] in actual_ids) for c in candidates],
                    candidate_count=total_candidates, eligible_count=total_candidates,
                    context={"selection_run_ids": run_ids, "selection_methods": methods,
                             "release_ids": [release_id], "frame_index": index, "scope": "frame",
                             "candidate_scope": "selection_runs", "candidate_source": "photo_selection_history"},
                )
                self.resilience.attach_release(trace, release_id)

    @staticmethod
    def _month_day_distance(target: date, month_day: Any) -> int | None:
        value = str(month_day or "")
        try:
            target_anchor = date(2000, target.month, target.day)
            candidate_anchor = date(2000, int(value[:2]), int(value[3:]))
        except (TypeError, ValueError):
            return None
        distance = abs((candidate_anchor - target_anchor).days)
        return min(distance, 366 - distance)

    @classmethod
    def _selection_adjustments(cls, row: dict[str, Any], *, target: date, now: datetime) -> dict[str, float]:
        try:
            display_count = max(0, int(row.get("display_count") or 0))
        except (TypeError, ValueError):
            display_count = 0
        day_distance = cls._month_day_distance(target, row.get("captured_month_day"))
        date_bonus = 0.0 if day_distance is None else 24.0 if day_distance == 0 else max(0.0, 8.0 - day_distance)
        recent_penalty = 0.0
        not_recent_bonus = 0.0
        if row.get("last_displayed_at"):
            try:
                seen = datetime.fromisoformat(str(row["last_displayed_at"]).replace("Z", "+00:00"))
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                days = max(0.0, (now - seen).total_seconds() / 86400)
                recent_penalty = 12.0 if days < 7 else 5.0 if days < 30 else 0.0
                not_recent_bonus = 8.0 if days >= 30 else 0.0
            except ValueError:
                pass
        return {
            "date_proximity_bonus": date_bonus,
            "display_history_count": float(display_count),
            "never_displayed_bonus": 10.0 if display_count == 0 else 0.0,
            "display_count_penalty": -min(display_count, 8) * 1.5,
            "not_recently_displayed_bonus": not_recent_bonus,
            "recent_display_penalty": -recent_penalty,
        }

    @classmethod
    def _pick_diverse_candidates(
        cls,
        rows: list[dict[str, Any]],
        *,
        limit: int,
        distances: dict[str, int] | None = None,
        already_selected: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        context = list(already_selected or [])
        picked: list[dict[str, Any]] = []
        remaining = list(rows)
        while remaining and len(picked) < limit:
            def sort_key(item: tuple[int, dict[str, Any]]) -> tuple[Any, ...]:
                index, row = item
                distance = distances.get(str(row.get("captured_month_day")), 999) if distances else int(row.get("day_distance") or 0)
                diversity = LocalSelectionPolicy._diversity_penalty(row, context)
                semantic = row.get("score_kind") == SEMANTIC_SCORE_KIND
                adjusted = float(row.get("combined_score") or 0.0) - (0.0 if semantic else diversity)
                stage = {"exact_day": 0, "nearby_day": 1, "ranked_fallback": 2}.get(str(row.get("match_type") or ""), 0)
                # A high AI score cannot repeatedly displace an unseen safe
                # candidate. Once all have appeared, rotate least-shown first.
                return (
                    exposure_count(row), row.get("seasonal_priority", stage),
                    0 if row.get("seasonal_priority") == 1000 else distance,
                    last_exposure_at(row), -adjusted,
                    diversity if semantic else 0.0, index, str(row.get("id") or ""),
                )

            _, chosen = min(enumerate(remaining), key=sort_key)
            picked.append(chosen)
            context.append(chosen)
            remaining.remove(chosen)
        return picked

    def _candidate_query(
        self,
        *,
        target: date,
        month_days: list[str] | None,
        older_only: bool,
        limit: int,
        candidate_years: list[int] | None = None,
        score_kind: str = SEMANTIC_SCORE_KIND,
        date_priorities: dict[str, int] | None = None,
        priority_min_score: float = 0,
        minimum_score: float | None = None,
    ) -> list[dict[str, Any]]:
        if score_kind not in {SEMANTIC_SCORE_KIND, LOCAL_QUALITY_SCORE_KIND}:
            raise ValueError("RENDER-005 不支援的選片評分來源")
        semantic_selection = score_kind == SEMANTIC_SCORE_KIND
        predicate = (
            RenderCandidateRepository.SEMANTIC_SQL_PREDICATE
            if semantic_selection
            else RenderCandidateRepository.LOCAL_SQL_PREDICATE
        )
        score_expression = (
            "COALESCE(a.final_ranking_score,a.ranking_score,a.semantic_score,0)"
            if semantic_selection
            else "COALESCE(p.local_candidate_score,0)"
        )
        combined_expression = score_expression
        result: list[dict[str, Any]] = []
        last_score: float | None = None
        last_count = 0
        last_priority = 0
        last_id = ""
        seen_contents: set[str] = set()
        # 檔案存在性無法安全地交給 SQLite；用固定批次掃描 SQL 已排序結果，
        # 每次只保留真正可用的候選，避免把大型照片庫 materialize 成 Dict。
        # photos has no durable burst_group_id column; captured_at is the
        # existing burst-proximity signal consumed by LocalSelectionPolicy.
        while date_priorities is not None or len(result) < max(limit, 1):
            with self.database.session() as connection:
                rows = connection.execute(
                    f"""
                    WITH content_exposure AS (
                        SELECT sha256,SUM(display_count) AS used_count,
                               MAX(COALESCE(last_displayed_at,'')) AS used_at
                        FROM photos WHERE length(sha256)=64 AND display_count>0
                        GROUP BY sha256
                    ), ranked_candidates AS (
                    SELECT p.id,p.library_id,p.relative_path,p.captured_at,p.captured_date,p.captured_month_day,
                           p.width,p.height,p.orientation,p.exif_orientation_original,
                           p.manual_orientation_rotation_cw,p.visual_orientation_rotation_cw,
                           p.visual_orientation_confidence,p.visual_orientation_ambiguous,
                           p.exif_json,p.screenshot_likelihood,p.exclusion_status,p.manual_override,a.raw_json,
                           p.sha256,p.perceptual_hash,p.difference_hash,p.duplicate_group_id,p.gps_lat,p.gps_lon,
                           p.e6_score,p.e6_contrast_score,
                           p.e6_subject_score,p.e6_skin_score,p.e6_text_score,
                           p.crop_focus_x,p.crop_focus_y,p.crop_manual_x,p.crop_manual_y,
                           p.crop_method,p.crop_face_count,l.root_path,
                           CASE WHEN a.score_kind='{SEMANTIC_SCORE_KIND}' THEN {score_expression} END ranking_score,
                           {score_expression} selection_score,
                           a.memory_score,
                           a.score_kind,a.schema_version,a.local_score,p.local_candidate_score,
                           p.display_count,p.last_displayed_at,p.selection_count,p.last_selected_at,
                           MAX(p.display_count,COALESCE(exposure.used_count,0)) exposure_count,
                           exposure.used_at AS content_last_exposure_at,
                           CASE WHEN ?=0 THEN 0 WHEN {score_expression}>=? THEN
                               COALESCE((SELECT value FROM json_each(?) WHERE key=p.captured_month_day),1000)
                               ELSE 1000 END date_priority,
                           {combined_expression} combined_score
                    FROM photos p
                    JOIN libraries l ON l.id=p.library_id
                    LEFT JOIN content_exposure exposure ON exposure.sha256=p.sha256
                    LEFT JOIN photo_analysis a ON a.id=(
                        SELECT latest.id FROM photo_analysis latest WHERE latest.photo_id=p.id
                        ORDER BY {preferred_analysis_order_sql('latest')} LIMIT 1
                    )
                    WHERE {predicate}
                      AND NOT EXISTS(SELECT 1 FROM photo_feedback f WHERE f.photo_id=p.id
                          AND f.feedback_type='SKIP_TEMPORARILY'
                          AND (f.expires_at IS NULL OR julianday(f.expires_at)>julianday(?))
                          AND (f.device_id IS NULL OR f.device_id IN (SELECT value FROM json_each(?))))
                      AND (?=0 OR p.captured_month_day IN (SELECT value FROM json_each(?)))
                      AND (?=0 OR (
                          p.captured_date IS NOT NULL
                          AND p.captured_date < printf('%04d-01-01', ?)
                      ))
                      AND (?=0 OR CAST(substr(p.captured_date,1,4) AS INTEGER)
                          IN (SELECT value FROM json_each(?)))
                    )
                    SELECT * FROM ranked_candidates
                    WHERE (? IS NULL OR selection_score>=?)
                      AND (? IS NULL OR exposure_count>? OR (exposure_count=? AND
                        (date_priority>? OR (date_priority=? AND
                        (combined_score<? OR (combined_score=? AND id>?))))))
                    ORDER BY exposure_count ASC,date_priority ASC,combined_score DESC,id LIMIT 250
                    """,  # noqa: S608 -- eligibility predicate is a fixed class constant
                    (
                        int(date_priorities is not None),
                        priority_min_score,
                        json.dumps(date_priorities or {}),
                        datetime.now(timezone.utc).isoformat(),
                        json.dumps(self._selection_devices.get()),
                        int(month_days is not None),
                        json.dumps(month_days or []),
                        int(older_only),
                        target.year,
                        int(bool(candidate_years)),
                        json.dumps(candidate_years or []),
                        minimum_score,
                        minimum_score,
                        last_score,
                        last_count,
                        last_count,
                        last_priority,
                        last_priority,
                        last_score,
                        last_score,
                        last_id,
                    ),
                ).fetchall()
            if not rows:
                break
            for stored in rows:
                safe = (self.candidates.safety_passed(stored) if semantic_selection
                        else self.candidates.local_safety_passed(stored))
                if self.candidates.available(stored) and safe:
                    content = str(stored["sha256"] or "")
                    if len(content) == 64:
                        if content in seen_contents:
                            continue
                        seen_contents.add(content)
                    candidate = dict(stored)
                    candidate["day_distance"] = self._month_day_distance(target, candidate.get("captured_month_day")) or 0
                    candidate.pop("raw_json", None)
                    candidate.pop("exif_json", None)
                    result.append(candidate)
                    if date_priorities is None and len(result) >= max(limit, 1):
                        break
            if date_priorities is not None:
                from inktime.app.domain.photos.seasonal_rotation import seasonal_order
                result = seasonal_order(result, target, priority_min_score, float(self.settings.get("render.repeat_high_score", 75)))[:max(limit, 1)]
            last_score = float(rows[-1]["combined_score"])
            last_count = int(rows[-1]["exposure_count"])
            last_priority = int(rows[-1]["date_priority"])
            last_id = str(rows[-1]["id"])
            if len(rows) < 250:
                break
        # 舊資料庫沒有構圖／E6 欄位值；只替最前面的候選照片做一次本機補算，
        # 避免為整個大型照片庫增加啟動延遲，也完全不會呼叫視覺模型。
        for row in result[: min(40, len(result))]:
            if row.get("crop_focus_x") is not None and row.get("e6_score") is not None:
                continue
            photo = self.photos.get_with_path(str(row["id"]))
            if photo is None:
                continue
            try:
                path = safe_join(Path(photo["root_path"]), photo["relative_path"], decode_url=False)
                if not path.is_file():
                    continue
                refreshed = self._ensure_render_features(photo, path)
            except (OSError, ValueError):
                continue
            for key in (
                "e6_score",
                "e6_contrast_score",
                "e6_subject_score",
                "e6_skin_score",
                "e6_text_score",
                "crop_focus_x",
                "crop_focus_y",
                "crop_manual_x",
                "crop_manual_y",
                "crop_method",
                "crop_face_count",
            ):
                row[key] = refreshed[key]
        now = datetime.now(timezone.utc)
        for row in result:
            stored_ranking = row.get("ranking_score")
            ranking = float(stored_ranking) if isinstance(stored_ranking, (int, float, str)) else 0.0
            row["raw_ranking_score"] = ranking
            if semantic_selection:
                row["ranking_percentile"] = None
                row["distinguishing_score"] = None
                raw_combined = ranking
                row["display_score"] = round(raw_combined, 2)
                row["local_quality_score"] = None
            else:
                raw_combined = float(row.get("selection_score") or 0.0)
                row["ranking_percentile"] = None
                row["distinguishing_score"] = None
                row["display_score"] = round(raw_combined, 2)
                row["local_quality_score"] = round(raw_combined, 2)
            adjustments = {} if semantic_selection else self._selection_adjustments(row, target=target, now=now)
            row["raw_combined_score"] = round(raw_combined, 2)
            row["score_components"] = {"base_combined_score": round(raw_combined, 2), **adjustments}
            row["combined_score"] = round(
                raw_combined
                + sum(value for key, value in adjustments.items() if key != "display_history_count"),
                2,
            )
        return sorted(
            result,
            key=lambda row: (
                -float(row["combined_score"]),
                str(row.get("captured_at") or ""),
                str(row.get("id") or ""),
            ),
        )

    def _select_candidates_for_score_kind(
        self,
        *,
        target: date,
        limit: int,
        candidate_years: list[int] | None,
        score_kind: str,
        already_selected: list[dict[str, Any]] | None = None,
        candidate_pool: list[dict[str, Any]] | None = None,
        composition_pool: bool = False,
    ) -> list[dict[str, Any]]:
        """Expand configured date fallbacks before reusing a displayed photo."""
        mode = str(self.settings.get("render.selection_mode", "history_today"))
        context = list(already_selected or [])
        selected_ids = {str(row["id"]) for row in context}
        seen_hashes = {str(row.get("sha256") or "") for row in context}
        pool: dict[str, dict[str, Any]] = {}

        def append(rows: list[dict[str, Any]], match_type: str, distances=None) -> None:
            for row in rows:
                identifier = str(row["id"])
                digest = str(row.get("sha256") or "")
                if identifier in selected_ids or identifier in pool or (len(digest) == 64 and digest in seen_hashes):
                    continue
                seen_hashes.add(digest)
                row["match_type"] = match_type
                row["day_distance"] = distances.get(str(row["captured_month_day"])) if distances else 0
                pool[identifier] = row

        if content_mode(self.settings) != "photo_only" and execution_mode(self.settings) == "seasonal_ai":
            window = int(self.settings.get("analysis.seasonal_window_days", 5))
            anchor = date(2000, target.month, target.day)
            priorities = {target.strftime("%m-%d"): 0}
            seasonal_distances = {target.strftime("%m-%d"): 0}
            for offset in range(1, window + 1):
                for sign, priority in ((-1, offset * 2 - 1), (1, offset * 2)):
                    day = (anchor + timedelta(days=sign * offset)).strftime("%m-%d")
                    priorities[day], seasonal_distances[day] = priority, offset
            rows = self._candidate_query(
                target=target,
                month_days=seasonal_month_days(target, window),
                older_only=False,
                limit=max(20, min(int(self.settings.get("render.local_candidate_limit", 200)), 1000)),
                candidate_years=candidate_years, score_kind=score_kind,
                date_priorities=priorities,
                priority_min_score=float(self.settings.get("render.seasonal_priority_min_score", 60)),
            )
            append(rows, "seasonal_window", seasonal_distances)
            for row in pool.values():
                row["seasonal_priority"] = int(row["date_priority"])
                row["match_type"] = ("seasonal_low_score" if row["seasonal_priority"] == 1000
                                     else "exact_day" if row["day_distance"] == 0 else "nearby_day")
            minimum = float(self.settings.get("render.seasonal_priority_min_score", 60))
            if (not any(float(row.get("selection_score") or 0) >= minimum for row in pool.values())
                    and self.settings.get("render.seasonal_outside_fallback", True)):
                outside = self._candidate_query(
                    target=target, month_days=None, older_only=False,
                    limit=max(500, limit), candidate_years=candidate_years, score_kind=score_kind,
                    minimum_score=minimum,
                )
                append(outside, "ranked_fallback")
        elif mode == "top_ranked":
            append(self._candidate_query(
                target=target,
                month_days=None,
                older_only=False,
                limit=max(500, limit),
                candidate_years=candidate_years,
                score_kind=score_kind,
            ), "top_ranked")
        else:
            append(self._candidate_query(
                target=target,
                month_days=[target.strftime("%m-%d")],
                older_only=True,
                limit=min(1000, max(100, limit * 10)),
                candidate_years=candidate_years,
                score_kind=score_kind,
            ), "exact_day")
            fallback = str(self.settings.get("render.history_today_fallback", "nearby_then_ranked"))
            window = int(self.settings.get("render.history_today_window_days", 7))
            def needs_fallback() -> bool:
                return composition_pool or sum(exposure_count(row) == 0 for row in pool.values()) < limit
            if needs_fallback() and window > 0 and fallback in {"nearby_then_ranked", "nearby_only"}:
                anchor = date(2000, target.month, target.day)
                distances: dict[str, int] = {}
                for offset in range(1, window + 1):
                    distances[(anchor - timedelta(days=offset)).strftime("%m-%d")] = offset
                    distances[(anchor + timedelta(days=offset)).strftime("%m-%d")] = offset
                append(self._candidate_query(
                    target=target, month_days=list(distances), older_only=True,
                    limit=min(1000, max(300, limit * 30)), candidate_years=candidate_years, score_kind=score_kind,
                ), "nearby_day", distances)
            if needs_fallback() and fallback in {"nearby_then_ranked", "ranked"}:
                append(self._candidate_query(
                    target=target, month_days=None, older_only=False,
                    limit=max(500, limit), candidate_years=candidate_years, score_kind=score_kind,
                ), "ranked_fallback")
        ordered = sorted(pool.values(), key=lambda row: (
            exposure_count(row),
            row.get("seasonal_priority",
                    {"exact_day": 0, "nearby_day": 1, "ranked_fallback": 2}.get(str(row.get("match_type") or ""), 0)),
            0 if row.get("seasonal_priority") == 1000 else int(row.get("day_distance") or 0), last_exposure_at(row),
            -float(row.get("combined_score") or 0), str(row["id"]),
        ))
        if execution_mode(self.settings) == "seasonal_ai":
            from inktime.app.domain.photos.seasonal_rotation import seasonal_order
            ordered = seasonal_order(ordered, target, float(self.settings.get("render.seasonal_priority_min_score", 60)), float(self.settings.get("render.repeat_high_score", 75)))
            if candidate_pool is not None:
                candidate_pool.extend(ordered)
            return ordered[:limit]
        if candidate_pool is not None:
            candidate_pool.extend(ordered)
        if limit >= len(ordered):
            return ordered
        return self._pick_diverse_candidates(ordered, limit=limit, already_selected=context)

    @staticmethod
    def _auto_candidate_stages(rows: list[dict[str, Any]]):
        # Ordering already applies the quality and history policy. Do not undo
        # the lottery by forcing every low-score unseen source ahead of repeats.
        yield list(rows)

    def _auto_photo_candidate_pool(self, *, target_date: date | None = None, record_history: bool = False, candidate_years=None) -> list[dict[str, Any]]:
        rows = self.select_candidates_details(1000, target_date=target_date, candidate_years=candidate_years, composition_pool=True, record_history=False)
        result = []
        recent_cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        for row in rows:
            photo = dict(row)
            photo["ever_displayed"] = bool(exposure_count(photo))
            try:
                displayed = datetime.fromisoformat(last_exposure_at(photo))
                displayed = displayed.replace(tzinfo=timezone.utc) if displayed.tzinfo is None else displayed
                photo["recently_displayed"] = displayed >= recent_cutoff
            except ValueError:
                photo["recently_displayed"] = False
            result.append(photo)
        return result

    def select_auto_photo_candidates(self, *args, device_ids=None, **kwargs):
        with self._device_selection_scope(device_ids):
            return self._select_auto_photo_candidates_scoped(*args, **kwargs)

    def _selection_policy(self) -> dict[str, Any]:
        mode = execution_mode(self.settings)
        seasonal = mode == "seasonal_ai" and content_mode(self.settings) != "photo_only"
        selection = self.settings.get("render.selection_mode", "history_today")
        fallback = self.settings.get("render.history_today_fallback", "nearby_then_ranked")
        if seasonal:
            fallback = ("seasonal_outside_high_score" if self.settings.get("render.seasonal_outside_fallback", True)
                        else "keep_current")
        elif selection == "top_ranked":
            fallback = "none"
        return {
            "execution_mode": mode, "seasonal": seasonal, "selection_mode": selection,
            "seasonal_window_days": self.settings.get("analysis.seasonal_window_days", 5) if seasonal else None,
            "history_today_window_days": self.settings.get("render.history_today_window_days", 7),
            "seasonal_priority_min_score": self.settings.get("render.seasonal_priority_min_score", 60),
            "fallback": fallback,
            "policy": "confirmed_display_quality_lottery_v3" if seasonal else "least_displayed_seasonal_date_v2",
        }

    def _select_auto_photo_candidates_scoped(
        self, quantity: int, *, frame_orientation: str, target_date: date | None = None, record_history: bool = False, candidate_years=None,
    ) -> list[dict[str, Any]]:
        # The configured pool bounds memory/work. Output quantity bounds frames,
        # not sources: an unpairable burst must not hide lower-ranked sources.
        rows = self._auto_photo_candidate_pool(target_date=target_date, record_history=record_history, candidate_years=candidate_years)
        frames = []
        for allowed in self._auto_candidate_stages(rows):
            frames = select_auto_photo_frames(allowed, frame_orientation=frame_orientation, count=quantity)
            if len(frames) >= quantity:
                break
        selected = [row for frame in frames for row in frame]
        if record_history:
            run_id = DisplayHistoryRepository(self.database).record_selection(
                target=target_date or self._today(), candidates=rows, selected=selected,
                method="automatic", context={**self._selection_policy(),
                    "requested_frames": quantity, "composition_pool": True, "candidate_years": candidate_years or [],
                    "seed_date": (target_date or self._today()).isoformat()},
            )
            for row in selected:
                row["selection_run_id"] = run_id
        return selected

    @contextmanager
    def _device_selection_scope(self, device_ids):
        if device_ids is None:
            yield
            return
        token = self._selection_devices.set(tuple(dict.fromkeys(str(value) for value in device_ids)))
        try:
            yield
        finally:
            self._selection_devices.reset(token)

    def select_candidates_details(self, quantity=None, *, device_ids=None, **kwargs):
        with self._device_selection_scope(device_ids):
            return self._select_candidates_details_scoped(quantity, **kwargs)

    def _select_candidates_details_scoped(
        self,
        quantity: int | None = None,
        *,
        target_date: date | None = None,
        candidate_years: list[int] | None = None,
        composition_pool: bool = False,
        paired_sources: bool = False,
        record_history: bool = False,
    ) -> list[dict[str, Any]]:
        limit = quantity if quantity is not None else int(self.settings.get("render.quantity", 5))
        pool_bound = max(20, min(int(self.settings.get("render.local_candidate_limit", 200)), 1000))
        limit = max(1, min(int(limit), pool_bound if composition_pool else (100 if paired_sources else 50)))
        target = target_date or self._today()
        # Presentation selects its own contract; background AI may still be busy.
        pool: list[dict[str, Any]] = []
        selected = self._select_candidates_for_score_kind(
            target=target,
            limit=limit,
            candidate_years=candidate_years,
            score_kind=self._selection_score_kind(),
            candidate_pool=pool,
            composition_pool=composition_pool,
        )
        if record_history:
            run_id = DisplayHistoryRepository(self.database).record_selection(
                target=target, candidates=pool, selected=selected, method="automatic",
                context={**self._selection_policy(), "candidate_years": candidate_years or [],
                         "requested_count": limit, "composition_pool": composition_pool},
            )
            for row in selected:
                row["selection_run_id"] = run_id
        return selected

    def select_candidates(self, quantity: int | None = None) -> list[str]:
        return [str(row["id"]) for row in self.select_candidates_details(quantity)]

    @staticmethod
    def _history_type_filter(value: str) -> str | None:
        return {
            "person": "人物",
            "travel": "旅行",
            "landscape": "風景",
        }.get(value)

    def _history_where(
        self, filters: dict[str, Any], *, month_day: str | None = None
    ) -> tuple[str, list[Any]]:
        score_kind = self._selection_score_kind()
        predicate = (
            RenderCandidateRepository.SEMANTIC_SQL_PREDICATE
            if score_kind == SEMANTIC_SCORE_KIND
            else RenderCandidateRepository.LOCAL_SQL_PREDICATE
        )
        clauses = [
            predicate,
            "p.captured_date IS NOT NULL",
        ]
        params: list[Any] = []
        start_year = filters.get("start_year")
        end_year = filters.get("end_year")
        if isinstance(start_year, int):
            clauses.append("p.captured_date>=?")
            params.append(f"{start_year:04d}-01-01")
        if isinstance(end_year, int):
            clauses.append("p.captured_date<=?")
            params.append(f"{end_year:04d}-12-31")
        if month_day:
            clauses.append("p.captured_month_day=?")
            params.append(month_day)
        type_name = self._history_type_filter(str(filters.get("type", "")))
        if type_name:
            clauses.append("EXISTS (SELECT 1 FROM json_each(COALESCE(a.types_json,'[]')) WHERE value=?)")
            params.append(type_name)
        for key, json_path in (
            ("city", "$.values.city_candidate"),
            ("country", "$.values.country_candidate"),
        ):
            value = str(filters.get(key, "")).strip()
            if value:
                clauses.append("lower(COALESCE(json_extract(a.semantic_json, ?),''))=lower(?)")
                params.extend((json_path, value))
        recent_days = filters.get("exclude_recent_days")
        if isinstance(recent_days, int) and recent_days > 0:
            clauses.append(
                "(p.display_count=0 OR COALESCE(julianday(p.last_displayed_at),julianday('now'))<julianday('now', ?))"
            )
            params.append(f"-{recent_days} days")
        if bool(filters.get("unseen_only")):
            clauses.append("p.display_count=0")
        return " AND ".join(clauses), params

    def _history_query_rows(
        self,
        filters: dict[str, Any],
        *,
        month_day: str | None = None,
        history_date: str | None = None,
        limit: int = 500,
        after: tuple[str | float, str] | None = None,
        order_by: str = "p.captured_at,p.id",
    ):
        """Fetch one bounded keyset page; never decode image contents here."""
        score_kind = self._selection_score_kind()
        score_expression = (
            "COALESCE(a.final_ranking_score,a.ranking_score,a.semantic_score,0)"
            if score_kind == SEMANTIC_SCORE_KIND
            else "COALESCE(p.local_candidate_score,0)"
        )
        where, params = self._history_where(filters, month_day=month_day)
        if history_date:
            where += " AND p.captured_date=?"
            params.append(history_date)
        allowed_orders = {
            "p.captured_at,p.id",
            "final_score DESC,p.id",
        }
        if order_by not in allowed_orders:
            raise ValueError("HISTORY-001 候選排序不合法")
        if order_by == "p.captured_at,p.id":
            continuation = "1=1"
            cursor_params: tuple[Any, ...] = ()
            order_clause = "COALESCE(captured_at,''),id"
            if after is not None:
                captured_at = str(after[0])
                continuation = "(COALESCE(captured_at,'')>? OR (COALESCE(captured_at,'')=? AND id>?))"
                cursor_params = (captured_at, captured_at, str(after[1]))
        else:
            continuation = "1=1"
            cursor_params = ()
            order_clause = "final_score DESC,id"
            if after is not None:
                score = float(after[0])
                continuation = "(final_score<? OR (final_score=? AND id>?))"
                cursor_params = (score, score, str(after[1]))
        with self.database.session() as connection:
            return connection.execute(
                f"""
                WITH history_rows AS (
                SELECT p.id,p.sha256,p.relative_path,p.captured_at,p.captured_date,p.captured_month_day,
                       p.local_candidate_score,p.exclusion_status,(p.display_count>0) AS confirmed_display,
                       p.manual_override,l.root_path,p.e6_score,
                       a.provider,a.model,a.prompt_version,a.schema_version,a.ranking_rule_version,
                       a.memory_score,a.visual_score,a.local_quality_score,a.final_ranking_score,
                       a.ranking_score,a.effective_special_level,a.local_score,a.score_kind,
                       a.types_json,a.semantic_json,
                       {score_expression} AS final_score
                FROM photos p
                JOIN libraries l ON l.id=p.library_id
                LEFT JOIN photo_analysis a ON a.id=(
                    SELECT latest.id FROM photo_analysis latest
                    WHERE latest.photo_id=p.id ORDER BY {preferred_analysis_order_sql('latest')} LIMIT 1
                )
                WHERE {where}
                )
                SELECT * FROM history_rows
                WHERE {continuation}
                ORDER BY {order_clause}
                LIMIT ?
                """,
                (*params, *cursor_params, max(1, min(limit, 500))),
            ).fetchall()

    def _usable_history_rows(self, rows) -> list[dict[str, Any]]:
        usable: list[dict[str, Any]] = []
        allowed = self.candidates.get_many(
            (item["id"] for item in rows), local=content_mode(self.settings) == "photo_only"
        )
        selection_kind = self._selection_score_kind()
        for stored in rows:
            row = dict(stored)
            eligible = allowed.get(str(row["id"]))
            if eligible and eligible.get("sha256") == row["sha256"]:
                row["available"] = True
                try:
                    details = json.loads(str(row.get("semantic_json") or "{}"))
                except json.JSONDecodeError:
                    details = {}
                values = details.get("values", {}) if isinstance(details, dict) else {}
                row["city"] = values.get("city_candidate")
                row["country"] = values.get("country_candidate")
                row["types"] = json.loads(str(row.get("types_json") or "[]"))
                row["analysis_score_kind"] = row.get("score_kind")
                row["selection_score_kind"] = selection_kind
                if row["selection_score_kind"] == LOCAL_QUALITY_SCORE_KIND:
                    row["local_quality_score"] = round(float(row.get("final_score") or 0.0), 2)
                    row["distinguishing_score"] = None
                    row["ranking_percentile"] = None
                else:
                    row["local_quality_score"] = None
                usable.append(row)
        return usable

    def _history_rows(
        self,
        filters: dict[str, Any],
        *,
        month_day: str | None = None,
        history_date: str | None = None,
        limit: int = 500,
        after: tuple[str | float, str] | None = None,
        order_by: str = "p.captured_at,p.id",
    ) -> list[dict[str, Any]]:
        return self._usable_history_rows(
            self._history_query_rows(
                filters,
                month_day=month_day,
                history_date=history_date,
                limit=limit,
                after=after,
                order_by=order_by,
            )
        )

    def _iter_history_rows(
        self,
        filters: dict[str, Any],
        *,
        month_day: str | None = None,
        history_date: str | None = None,
        order_by: str = "p.captured_at,p.id",
    ):
        after: tuple[str | float, str] | None = None
        while True:
            raw_batch = self._history_query_rows(
                filters,
                month_day=month_day,
                history_date=history_date,
                limit=500,
                after=after,
                order_by=order_by,
            )
            if not raw_batch:
                break
            yield from self._usable_history_rows(raw_batch)
            if len(raw_batch) < 500:
                break
            last = raw_batch[-1]
            if order_by == "p.captured_at,p.id":
                after = (str(last["captured_at"] or ""), str(last["id"]))
            else:
                after = (float(last["final_score"] or 0), str(last["id"]))

    def _history_dates(self, filters: dict[str, Any]) -> list[str]:
        """Return dates only, so a 100,000-row library is never materialized for a random pick."""
        where, params = self._history_where(filters)
        analysis_join = (
            "JOIN libraries l ON l.id=p.library_id "
            "LEFT JOIN photo_analysis a ON a.id=(SELECT latest.id FROM photo_analysis latest "
            f"WHERE latest.photo_id=p.id ORDER BY {preferred_analysis_order_sql('latest')} LIMIT 1)"
        )
        with self.database.session() as connection:
            rows = connection.execute(
                f"SELECT DISTINCT p.captured_date AS history_date FROM photos p "  # noqa: S608 - clauses are fixed local SQL fragments
                f"{analysis_join} "
                f"WHERE {where} ORDER BY history_date",
                params,
            ).fetchall()
        return [str(row["history_date"]) for row in rows]

    @staticmethod
    def _validated_history_filters(payload: dict[str, Any]) -> dict[str, Any]:
        filters: dict[str, Any] = {}
        for key in ("start_year", "end_year", "exclude_recent_days"):
            if key not in payload or payload[key] is None:
                continue
            if key == "exclude_recent_days":
                parsed = json_int(
                    payload,
                    key,
                    minimum=0,
                    maximum=3650,
                    error_prefix="HISTORY-001",
                )
            else:
                parsed = json_int(
                    payload,
                    key,
                    minimum=1900,
                    maximum=2200,
                    error_prefix="HISTORY-001",
                )
            filters[key] = parsed
        if filters.get("start_year", 1900) > filters.get("end_year", 2200):
            raise ValueError("HISTORY-001 起始年份不得晚於結束年份")
        type_name = str(payload.get("type", "")).strip()
        if type_name and type_name not in {"person", "travel", "landscape"}:
            raise ValueError("HISTORY-001 照片類型不合法")
        filters["type"] = type_name
        filters["city"] = str(payload.get("city", "")).strip()[:80]
        filters["country"] = str(payload.get("country", "")).strip()[:80]
        filters["unseen_only"] = json_bool(payload, "unseen_only", default=False)
        return filters

    def select_random_history_day(
        self, payload: dict[str, Any], *, rng: random.Random | None = None
    ) -> dict[str, Any]:
        filters = self._validated_history_filters(payload)
        dates = self._history_dates(filters)
        if not dates:
            return {
                "status": "empty",
                "message": "找不到符合所有篩選條件且目前檔案可用的歷史照片；未放寬任何條件。",
                "filters": filters,
            }
        picker = rng or random.SystemRandom()
        remaining = list(dates)
        while remaining:
            chosen_date = picker.choice(remaining)
            candidates = list(
                self._iter_history_rows(filters, month_day=chosen_date[5:10], history_date=chosen_date)
            )
            if candidates:
                candidates.sort(key=lambda row: (-float(row["final_score"]), str(row["id"])))
                return self._history_selection(chosen_date, candidates, "random_history_day", filters)
            remaining.remove(chosen_date)
        return {
            "status": "empty",
            "message": "找不到符合所有篩選條件且目前檔案可用的歷史照片；未放寬任何條件。",
            "filters": filters,
        }

    def reroll_history_day(
        self, payload: dict[str, Any], *, rng: random.Random | None = None
    ) -> dict[str, Any]:
        month_day = str(payload.get("month_day", "")).strip()
        if parse_photo_date(f"2000-{month_day}", warn=False) is None:
            raise ValueError("HISTORY-001 month_day 必須是 MM-DD")
        filters = self._validated_history_filters(payload)
        current_id = str(payload.get("current_photo_id", "")).strip()
        rows = (
            row
            for row in self._iter_history_rows(
                filters,
                month_day=month_day,
                order_by="final_score DESC,p.id"
                if str(payload.get("mode")) == "top_n"
                else "p.captured_at,p.id",
            )
            if str(row["id"]) != current_id
        )
        mode = str(payload.get("mode", "random"))
        if mode not in {"random", "weighted", "top_n", "prefer_unseen", "prefer_travel", "prefer_person"}:
            raise ValueError("HISTORY-001 同日重抽模式不合法")
        picker = rng or random.SystemRandom()
        selected = None
        seen = 0
        preferred_seen = 0
        weighted_total = 0.0
        top_limit = json_int(
            payload,
            "top_n",
            default=10,
            minimum=1,
            maximum=100,
            error_prefix="HISTORY-001",
        )
        fallback = None

        def reservoir(current, candidate, count: int):
            return candidate if current is None or picker.choice(range(count)) == 0 else current

        for row in rows:
            seen += 1
            fallback = reservoir(fallback, row, seen)
            if mode == "top_n":
                if seen > top_limit:
                    continue
                selected = reservoir(selected, row, seen)
            elif mode == "weighted":
                weight = max(0.1, float(row["final_score"]))
                weighted_total += weight
                random_value = getattr(picker, "random", random.SystemRandom().random)()
                if selected is None or random_value < weight / weighted_total:
                    selected = row
            elif mode in {"prefer_travel", "prefer_person"}:
                wanted = "旅行" if mode == "prefer_travel" else "人物"
                if wanted in row.get("types", []):
                    preferred_seen += 1
                    selected = reservoir(selected, row, preferred_seen)
            elif mode == "prefer_unseen":
                if not row["confirmed_display"]:
                    preferred_seen += 1
                    selected = reservoir(selected, row, preferred_seen)
            else:
                selected = reservoir(selected, row, seen)
        selected = selected or fallback
        if selected is None:
            return {
                "status": "empty",
                "message": "此月日沒有其他符合條件的可用照片，沒有重試或改選其他日期。",
                "filters": filters,
                "month_day": month_day,
            }
        population = min(seen, top_limit) if mode == "top_n" else preferred_seen or seen
        result = self._history_selection(
            str(selected["captured_at"])[:10], [selected], f"same_day_{mode}", filters
        )
        for item in (result, selected):
            item.update(candidate_count=seen, sampling_count=population, returned_count=1)
        return result

    def _history_selection(
        self, history_date: str, candidates: list[dict[str, Any]], method: str, filters: dict[str, Any]
    ) -> dict[str, Any]:
        for candidate in candidates:
            candidate.update(candidate_count=len(candidates), sampling_count=len(candidates), returned_count=len(candidates))
            candidate["selection_method"] = method
            candidate["history_date"] = history_date
            candidate["month_day"] = history_date[5:10]
            candidate["final_score"] = round(float(candidate["final_score"]), 2)
        return {
            "status": "ok",
            "history_date": history_date,
            "month_day": history_date[5:10],
            "candidate_count": len(candidates), "sampling_count": len(candidates), "returned_count": len(candidates),
            "selection_method": method,
            "filters": filters,
            "candidates": candidates,
        }

    def record_display(
        self, photo_ids: list[str], *, selection_method: str, history_date: str, release_id: str | None = None
    ) -> None:
        if not photo_ids:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self.database.session() as connection:
            connection.executemany(
                "INSERT INTO display_history(photo_id,history_date,selection_method,release_id,displayed_at,metadata_json) VALUES (?,?,?,?,?,?)",
                [(photo_id, history_date, selection_method, release_id, now, "{}") for photo_id in photo_ids],
            )

    def rollback(self, release_id: str) -> None:
        self.release_coordinator.rollback(release_id)


class PreviewNeedsDecode(Exception):
    """Missing oriented dimensions must be resolved by the preview worker."""
