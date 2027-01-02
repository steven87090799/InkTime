from __future__ import annotations

from inktime.app.domain.rendering.palette import quantization_parameters

from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256, file_digest
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import BinaryIO, Any, cast
from uuid import uuid4

from PIL import Image, ImageDraw, ImageOps

from inktime.app.domain.rendering import (
    AtomicReleasePublisher,
    DeviceTestReleaseStore,
    FONT_COMPATIBILITY_TEXT,
    FontManager,
    encode_image,
    palette_for_profile,
    render_photo,
)
from inktime.app.db import Database
from inktime.app.core.locks import FcntlLockProvider
from inktime.app.domain.analysis.scoring import preferred_analysis_order_sql
from inktime.app.domain.photos import LocationResolver
from inktime.app.domain.rendering.text_mask import render_plan_text_mask
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.repositories.render_candidates import RenderCandidateRepository
from inktime.app.repositories.settings import SettingsRepository
from inktime.app.services.device_releases import payload_entry_from_manifest
from inktime.app.services.release_coordinator import ReleaseCoordinator
from inktime.app.services.rendering import (
    PORTRAIT_ONLY_LAYOUTS,
    RenderService,
    draw_caption_footer,
)
from inktime.app.services.weather import WeatherService
from inktime.app.workers.process_boundary import ProcessCallError

from inktime.app.domain.photos.formats import SUPPORTED_IMAGE_EXTENSIONS, safe_image_open, bounded_rgb


def _atomic_png_file(path: Path, image: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        image.save(temporary, "PNG", optimize=True)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _open_saved_upload(path_value: str, suffix: str, *, apply_exif: bool = True) -> tuple[Image.Image, str]:
    path = Path(path_value)
    with safe_image_open(path) as opened:
        source_size = f"{opened.width}x{opened.height}"
        image = bounded_rgb(opened, 1600, apply_exif=apply_exif)
    return image, source_size


def _photo_renderer_fit(image: Image.Image, fit: str, high_quality: bool = True) -> tuple[Image.Image, str]:
    """Adapt the shared fit contract to the legacy A/B renderer boundary.

    ``photo_renderer.prepare_photo_canvas`` intentionally accepts only its
    historical contain/cover modes.  Normalizing stretch_fill here keeps the
    boundary single and gives that renderer an exact-aspect input, so its
    existing cover operation cannot crop or letterbox any pixels.
    """
    if fit == "stretch_fill":
        return image.resize((480, 800), Image.Resampling.LANCZOS if high_quality else Image.Resampling.BICUBIC), "cover"
    return image, fit


def _overlay_simulator_caption(
    image: Image.Image,
    *,
    caption: str,
    font_manager: FontManager,
    font_reference: str,
) -> Image.Image:
    """Add the simulator-only caption through the formal footer helper."""
    text = str(caption or "").strip()
    if not text:
        return image
    font_path = font_manager.validate_reference(
        font_reference, f"{FONT_COMPATIBILITY_TEXT}{text}"
    )
    preview = image.copy().convert("RGB")
    draw = ImageDraw.Draw(preview)
    footer_top = max(0, preview.height - 120)
    draw.rectangle((0, footer_top, preview.width, preview.height), fill="white")
    draw.line((20, footer_top + 4, preview.width - 20, footer_top + 4), fill="black", width=2)
    draw_caption_footer(
        draw,
        text,
        font_path=font_path,
        x=22,
        top=footer_top + 12,
        bottom=preview.height - 12,
        width=max(1, preview.width - 44),
        fill="black",
        wrap_enabled=True,
        maximum_lines=2,
        minimum_font_size=17,
    )
    return preview


def _captioned_renderer_outputs(
    result,
    *,
    settings: dict[str, Any],
    profile_key: str,
    profile,
):
    """Freeze one legal ephemeral caption into both preview and payload paths."""
    caption = str(settings.get("caption", "")).strip()
    if not caption:
        return result.source, result.encoded
    font_manager = FontManager(
        Path(str(settings["font_root"])), Path(str(settings["font_builtin_root"]))
    )
    source = _overlay_simulator_caption(
        result.source,
        caption=caption,
        font_manager=font_manager,
        font_reference=str(settings.get("font_reference", "")),
    )
    processed = _overlay_simulator_caption(
        result.processed,
        caption=caption,
        font_manager=font_manager,
        font_reference=str(settings.get("font_reference", "")),
    )
    encoded = encode_image(
        processed,
        profile_key=profile_key,
        profile=profile,
        dither=str(result.options["dither"]),
        color_distance=str(result.options["color_distance"]),
        strength=float(result.options["error_strength"]),
        linear_light=bool(result.options.get("linear_light", True)),
        protected_mask=result.protected_mask,
    )
    return source, encoded


def _prepare_compare_child(
    *, settings: dict[str, Any], input_path: str, prepared_path: str
) -> dict[str, Any]:
    prepared = Path(prepared_path)
    prepared.mkdir(mode=0o700, parents=True)
    from inktime.app.domain.rendering.photo_renderer import resolve_photo_options
    configuration = dict(settings["configuration"])
    options = resolve_photo_options(str(configuration["preset"]), dict(configuration["overrides"]))
    image, source_size = _open_saved_upload(
        input_path, str(settings["input_suffix"]), apply_exif=bool(options.get("exif_orientation", True))
    )
    renderer_image, renderer_fit = _photo_renderer_fit(image, str(settings["fit"]), bool(options["high_quality_resize"]))
    result = render_photo(
        renderer_image,
        profile_key=str(settings["profile"]),
        preset=str(configuration["preset"]),
        overrides=dict(configuration["overrides"]),
        fit=renderer_fit,
        palette_rgb=configuration.get("palette_rgb"),
        palette_lab=configuration.get("palette_lab"),
        palette_version=str(configuration["palette_version"]),
        text_regions=list(configuration.get("text_regions", [])),
        face_regions=list(configuration.get("face_regions", [])),
    )
    profile = palette_for_profile(
        str(settings["profile"]),
        rgb_values=configuration.get("palette_rgb"),
        lab_values=configuration.get("palette_lab"),
        palette_version=str(configuration["palette_version"]),
    )
    captioned_source, captioned_encoded = _captioned_renderer_outputs(
        result,
        settings=settings,
        profile_key=str(settings["profile"]),
        profile=profile,
    )
    started = datetime.now(timezone.utc)
    legacy = encode_image(
        captioned_source,
        profile_key=str(settings["profile"]),
        dither="gooddisplay",
        color_distance="rgb",
        strength=1.0,
    )
    legacy_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    outputs = {
        "original": captioned_source,
        "legacy": legacy.preview,
        "new": captioned_encoded.preview,
    }
    for name, output in {
        "original": outputs["original"],
        "legacy": outputs["legacy"],
        "new": outputs["new"],
    }.items():
        _atomic_png_file(prepared / f"{name}.png", output)
    return {
        "source_size": source_size,
        "payload_bytes": len(captioned_encoded.payload),
        "render_ms": result.render_ms,
        "legacy_render_ms": legacy_ms,
        "preset": str(configuration["requested_preset"]),
        "source_preset": result.preset,
        "dither": result.options["dither"],
        "color_distance": result.options["color_distance"],
        "linear_light": bool(result.options.get("linear_light")),
        **quantization_parameters(profile, result.options["dither"], result.options["color_distance"],
                                  float(result.options.get("error_strength", 1.0))),
        "palette": RenderWorkloadService._palette_statistics(
            captioned_encoded.preview, captioned_encoded.palette
        ),
        "publish_source": "server_original_upload_only",
        "model": "disabled",
        "cache_hit": False,
        "stage": "preview_completed",
    }


def _prepare_simulator_child(
    *, settings: dict[str, Any], input_path: str, prepared_path: str
) -> dict[str, Any]:
    prepared = Path(prepared_path)
    prepared.mkdir(mode=0o700, parents=True)
    image, source_size = _open_saved_upload(input_path, str(settings["input_suffix"]))
    size = (480, 800)
    fit = str(settings["fit"])
    if fit == "stretch_fill":
        canvas = image.resize(size, Image.Resampling.LANCZOS)
    elif fit == "cover":
        canvas = ImageOps.fit(image, size, method=Image.Resampling.LANCZOS)
    else:
        fitted = ImageOps.contain(image, size, method=Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", size, "white")
        canvas.paste(
            fitted,
            ((canvas.width - fitted.width) // 2, (canvas.height - fitted.height) // 2),
        )
    caption = str(settings.get("caption", "")).strip()
    if caption:
        caption_fonts = FontManager(
            Path(str(settings["font_root"])), Path(str(settings["font_builtin_root"]))
        )
        canvas = _overlay_simulator_caption(
            canvas,
            caption=caption,
            font_manager=caption_fonts,
            font_reference=str(settings.get("font_reference", "")),
        )
    encoded = encode_image(
        canvas,
        profile_key=str(settings["profile"]),
        dither=str(settings["dither"]),
        color_distance=str(settings["color_distance"]),
        strength=float(settings["strength"]),
    )
    _atomic_png_file(prepared / "preview.png", encoded.preview)
    return {
        "source_size": source_size,
        "payload_bytes": len(encoded.payload),
        "profile": str(settings["profile"]),
        "dither": str(settings["dither"]),
        "stage": "preview_completed",
    }


def _prepare_test_release_child(
    *, settings: dict[str, Any], input_path: str, prepared_path: str
) -> dict[str, Any]:
    prepared = Path(prepared_path)
    prepared.mkdir(mode=0o700, parents=True)
    from inktime.app.domain.rendering.photo_renderer import resolve_photo_options
    configuration = dict(settings["configuration"])
    options = resolve_photo_options(str(configuration["preset"]), dict(configuration["overrides"]))
    image, source_size = _open_saved_upload(
        input_path, str(settings["input_suffix"]), apply_exif=bool(options.get("exif_orientation", True))
    )
    renderer_image, renderer_fit = _photo_renderer_fit(image, str(settings["fit"]), bool(options["high_quality_resize"]))
    result = render_photo(
        renderer_image,
        profile_key=str(settings["profile"]),
        preset=str(configuration["preset"]),
        overrides=dict(configuration["overrides"]),
        fit=renderer_fit,
        palette_rgb=configuration.get("palette_rgb"),
        palette_lab=configuration.get("palette_lab"),
        palette_version=str(configuration["palette_version"]),
        text_regions=list(configuration.get("text_regions", [])),
        face_regions=list(configuration.get("face_regions", [])),
    )
    profile = palette_for_profile(
        str(settings["profile"]),
        rgb_values=configuration.get("palette_rgb"),
        lab_values=configuration.get("palette_lab"),
        palette_version=str(configuration["palette_version"]),
    )
    _source, encoded = _captioned_renderer_outputs(
        result,
        settings=settings,
        profile_key=str(settings["profile"]),
        profile=profile,
    )
    (prepared / "payload.bin").write_bytes(encoded.payload)
    _atomic_png_file(prepared / "preview.png", encoded.preview)
    return {
        "source_size": source_size,
        "preset": configuration["requested_preset"],
        "source_preset": result.preset,
        "pipeline": result.options,
        "dither": str(result.options["dither"]),
        "color_distance": str(result.options["color_distance"]),
        "dither_strength": float(result.options["error_strength"]),
        "linear_light": bool(result.options.get("linear_light")),
        **quantization_parameters(profile, result.options["dither"], result.options["color_distance"],
                                  float(result.options.get("error_strength", 1.0))),
        "palette": [
            {"code": color.code, "name": color.name, "rgb": list(color.rgb)}
            for color in encoded.palette
        ],
        "caption": str(settings.get("caption", "")).strip(),
        "font_reference": str(settings.get("font_reference", "")),
    }


def _prepare_library_preview_child(
    *,
    settings: dict[str, Any],
    database_path: str,
    prepared_path: str,
    font_root: str,
    font_builtin_root: str,
    location_csv: str,
) -> dict[str, Any]:
    """Render only against a private database snapshot and prepared directory."""

    prepared = Path(prepared_path)
    prepared.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = Database(Path(database_path))
    settings_repository = SettingsRepository(database)
    publisher = AtomicReleasePublisher(prepared / "release-sandbox")
    service = RenderService(
        database,
        PhotoRepository(database),
        settings_repository,
        FontManager(Path(font_root), Path(font_builtin_root)),
        publisher,
        RenderCandidateRepository(database),
        ReleaseCoordinator(database, publisher),
        LocationResolver(Path(location_csv)),
        WeatherService(settings_repository),
    )
    arguments = dict(settings["arguments"])
    if arguments.get("render_plan"):
        image = service._render_plan_image(arguments["render_plan"])
    else:
        image = service.render_photo(
            str(arguments["photo_id"]),
            layout=arguments.get("layout"),
            crop_x=arguments.get("crop_x"),
            crop_y=arguments.get("crop_y"),
            secondary_photo_id=arguments.get("secondary_photo_id"),
            orientation=arguments.get("orientation"),
            fit_mode=arguments.get("fit_mode"),
            primary_caption=arguments.get("primary_caption"),
            secondary_caption=arguments.get("secondary_caption"),
            calendar_display_date=arguments.get("calendar_display_date"),
        )
    quantized = bool(arguments.get("quantized"))
    if quantized:
        with render_plan_text_mask(arguments.get("render_plan")) as text_mask:
            image = encode_image(
                image,
                profile_key=str(arguments["profile"]),
                dither=str(arguments["effective_dither"]),
                color_distance=str(arguments["color_distance"]),
                strength=float(arguments["dither_strength"]),
                protected_mask=text_mask,
            ).preview
    layout_key = str(arguments.get("layout") or settings_repository.get("render.layout", "auto_photo"))
    orientation_key = str(
        arguments.get("orientation") or settings_repository.get("render.frame_orientation", "landscape")
    )
    plan = arguments.get("render_plan") or {}
    layout_key = plan.get("layout") or layout_key
    orientation_key = plan.get("orientation") or ("portrait" if layout_key in PORTRAIT_ONLY_LAYOUTS else orientation_key)
    if orientation_key == "landscape":
        image = image.transpose(Image.Transpose.ROTATE_90)
    _atomic_png_file(prepared / "preview.png", image)
    return {
        "stage": "preview_completed",
        "layout": layout_key,
        "orientation": orientation_key,
        "geometry": plan.get("geometry"),
        "auto_pair_spacing": plan.get("auto_pair_spacing"),
        "width": image.width,
        "height": image.height,
        "quantized": quantized,
        "requested_dither": arguments.get("requested_dither"),
        "effective_dither": arguments.get("effective_dither"),
        "override_source": arguments.get("override_source"),
    }


def _prepare_dual_pair_compare_child(
    *,
    settings: dict[str, Any],
    database_path: str,
    prepared_path: str,
    font_root: str,
    font_builtin_root: str,
    location_csv: str,
) -> dict[str, Any]:
    """Render the four frozen dual-photo plans in one isolated renderer child."""
    prepared = Path(prepared_path)
    prepared.mkdir(mode=0o700, parents=True, exist_ok=True)
    database = Database(Path(database_path))
    settings_repository = SettingsRepository(database)
    publisher = AtomicReleasePublisher(prepared / "release-sandbox")
    service = RenderService(
        database,
        PhotoRepository(database),
        settings_repository,
        FontManager(Path(font_root), Path(font_builtin_root)),
        publisher,
        RenderCandidateRepository(database),
        ReleaseCoordinator(database, publisher),
        LocationResolver(Path(location_csv)),
        WeatherService(settings_repository),
    )
    previews: list[dict[str, Any]] = []
    for index, plan in enumerate(settings["plans"]):
        image = service._render_plan_image(dict(plan))
        with render_plan_text_mask(plan) as text_mask:
            image = encode_image(
                image,
                profile_key=str(plan["profile"]),
                dither=str(plan["effective_dither"]),
                color_distance=str(settings["color_distance"]),
                strength=float(settings["dither_strength"]),
                protected_mask=text_mask,
            ).preview
        if str(plan["orientation"]) == "landscape":
            image = image.transpose(Image.Transpose.ROTATE_90)
        name = f"preview_{index}.png"
        _atomic_png_file(prepared / name, image)
        previews.append(
            {
                "name": name,
                "layout": plan["layout"],
                "orientation": plan["orientation"],
                "profile": plan["profile"],
                "effective_dither": plan["effective_dither"],
                "primary_photo_id": plan["primary_photo_id"],
                "secondary_photo_id": plan["secondary_photo_id"],
                "primary_caption": plan["primary_caption"],
                "secondary_caption": plan.get("secondary_caption"),
            }
        )
    return {"stage": "dual_pair_compare_completed", "previews": previews}


class RenderWorkloadService:
    """Persist bounded private inputs/results for existing background Jobs."""

    def __init__(
        self,
        root: Path,
        publisher,
        devices,
        release_dir: Path,
        settings_repository,
        process_boundary,
        job_repository,
    ) -> None:
        self.root = root.resolve()
        self.input_root = self.root / "inputs"
        self.result_root = self.root / "results"
        self.prepared_root = self.root / "prepared"
        self.input_root.mkdir(parents=True, exist_ok=True)
        self.result_root.mkdir(parents=True, exist_ok=True)
        self.prepared_root.mkdir(parents=True, exist_ok=True)
        self.publisher = publisher
        self.devices = devices
        self.release_dir = release_dir.resolve()
        self.settings = settings_repository
        self.process_boundary = process_boundary
        self.jobs = job_repository
        self._files = FcntlLockProvider()
        self._files_lock = self.root / ".maintenance.lock"
        self._staging_owners: dict[str, Any] = {}
        self.retention = timedelta(days=2)
        self.max_result_entries = 128
        self.max_result_bytes = 256 * 1024 * 1024
        self._metrics = {"compare_cache_hit": 0, "compare_cache_miss": 0}

    @staticmethod
    def _validate_token(token: str) -> str:
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise ValueError("RENDER-008 背景渲染識別碼不合法")
        return token

    @staticmethod
    def _atomic_png(path: Path, image: Image.Image) -> None:
        _atomic_png_file(path, image)

    def save_input(self, image: Image.Image) -> tuple[str, str]:
        token = uuid4().hex
        destination = self.input_root / f"{token}.png"
        self._reserve_input(token, image.width * image.height * 4 + 65536)
        try:
            self._atomic_png(destination, image.convert("RGB"))
            self._record_input_size(token, destination.stat().st_size)
            with destination.open("rb") as source:
                digest = file_digest(source, "sha256").hexdigest()
        except Exception:
            self.delete_input(token, suffix=".png")
            raise
        return token, digest

    @staticmethod
    def _input_file_token(path: Path) -> str:
        # Also cover the temporary .TOKEN-random.upload while an upload streams.
        return path.name.lstrip(".")[:32]

    def _reserve_input(self, token: str, maximum_bytes: int) -> None:
        self.cleanup()
        owner = self.jobs.database.try_acquire_operation_lock("render-staging-" + token[:3])
        if owner is None:
            raise ValueError("RENDER-009 上傳準備忙碌，請稍後再試")
        try:
            with self._files.exclusive(self._files_lock):
                with self.jobs.database.session() as connection:
                    leases = connection.execute("SELECT token,size_bytes FROM render_input_leases").fetchall()
                leased = {str(row[0]) for row in leases}
                extra = [path for path in self.input_root.iterdir() if path.is_file() and self._input_file_token(path) not in leased]
                total = sum(int(row[1]) for row in leases) + sum(path.stat().st_size for path in extra)
                if len(leases) + len(extra) >= 128 or total + maximum_bytes > self.max_result_bytes:
                    raise ValueError("RENDER-009 輸入容量已滿；保留可續行／尚未落帳的輸入，請完成或取消既有工作")
                with self.jobs.database.transaction(operation="render_input_reserve") as connection:
                    connection.execute("INSERT INTO render_input_leases(token,size_bytes,created_at) VALUES (?,?,?)",
                                       (token, maximum_bytes, datetime.now(timezone.utc).isoformat()))
            self._staging_owners[token] = owner
        except Exception:
            owner.close()
            raise

    def _release_staging_owner(self, token: str) -> None:
        owner = self._staging_owners.pop(token, None)
        if owner is not None:
            owner.close()

    def _record_input_size(self, token: str, size: int) -> None:
        with self.jobs.database.transaction(operation="render_input_size") as connection:
            connection.execute("UPDATE render_input_leases SET size_bytes=? WHERE token=?", (size, token))

    def bind_input(self, token: str, job_id: str) -> None:
        self._validate_token(token)
        with self.jobs.database.transaction(operation="render_input_bind") as connection:
            job = connection.execute("SELECT settings_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job or json.loads(str(job[0])).get("input_token") != token:
                raise ValueError("RENDER-008 工作與輸入身分不符")
            cursor = connection.execute("UPDATE render_input_leases SET job_id=?,staged=0 WHERE token=? AND staged=1", (job_id, token))
            if cursor.rowcount != 1:
                raise ValueError("RENDER-008 缺少上傳 reservation")
        self._release_staging_owner(token)

    def save_upload(self, stream: BinaryIO, *, suffix: str, max_bytes: int) -> tuple[str, str]:
        if suffix not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError("IMG-002 照片格式不支援")
        token = uuid4().hex
        destination = self.input_root / f"{token}{suffix}"
        self._reserve_input(token, int(max_bytes))
        temporary: Path | None = None
        digest = sha256()
        size = 0
        try:
            handle, temporary_name = tempfile.mkstemp(prefix=f".{token}-", suffix=".upload", dir=self.input_root)
            os.close(handle)
            temporary = Path(temporary_name)
            with temporary.open("wb") as output:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > int(max_bytes):
                        raise ValueError("IMG-002 照片不可超過 25 MiB")
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            if size == 0:
                raise ValueError("IMG-002 照片內容不可為空")
            os.replace(temporary, destination)
            self._record_input_size(token, size)
            return token, digest.hexdigest()
        except Exception:
            self.delete_input(token, suffix=suffix)
            raise
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def save_file(self, source: Path, *, max_bytes: int) -> tuple[str, str, str]:
        suffix = source.suffix.lower()
        if not source.is_file() or source.stat().st_size > int(max_bytes):
            raise ValueError("IMG-002 照片不可超過 25 MiB")
        with source.open("rb") as stream:
            token, digest = self.save_upload(stream, suffix=suffix, max_bytes=max_bytes)
        return token, digest, suffix

    def input_path(self, token: str, *, suffix: str) -> Path:
        self._validate_token(token)
        if suffix not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError("invalid input suffix")
        return self.input_root / f"{token}{suffix}"

    def delete_input(self, token: str, *, suffix: str) -> None:
        path = self.input_path(token, suffix=suffix)
        try:
            with self._files.exclusive(self._files_lock):
                path.unlink(missing_ok=True)
                with self.jobs.database.transaction(operation="render_input_delete") as connection:
                    connection.execute("DELETE FROM render_input_leases WHERE token=?", (token,))
        finally:
            self._release_staging_owner(token)

    def _open_input(self, token: str) -> Image.Image:
        path = self.input_root / f"{self._validate_token(token)}.png"
        with Image.open(path) as opened:
            opened.load()
            return opened.convert("RGB")

    def _result_url(self, token: str, name: str) -> str:
        return f"/api/v1/rendering/background-results/{token}/{name}.png"

    def result_path(self, token: str, name: str) -> Path:
        self._validate_token(token)
        if name not in {"original", "legacy", "new", "preview", "pair0", "pair1", "pair2", "pair3"}:
            raise ValueError("invalid render result name")
        return self.result_root / token / f"{name}.png"

    def save_background_preview(self, image: Image.Image) -> str:
        token = uuid4().hex
        self._atomic_png(self.result_path(token, "preview"), image)
        self.cleanup()
        return self._result_url(token, "preview")

    @staticmethod
    def _preview_database_snapshot(source: Path, destination: Path, plans: Iterable[dict[str, Any]]) -> None:
        """Capture only the chosen photos and settings in an isolated child database."""
        photo_ids = json.dumps(sorted({
            str(plan[key]) for plan in plans
            for key in ("primary_photo_id", "secondary_photo_id") if plan.get(key)
        }))
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(destination, uri=True)) as snapshot:
            snapshot.execute("ATTACH DATABASE ? AS upstream", (f"{source.resolve().as_uri()}?mode=ro",))
            snapshot.execute("BEGIN")
            snapshot.execute(
                """CREATE TABLE settings AS SELECT * FROM upstream.settings
                   WHERE key LIKE 'render.%' OR key IN ('general.timezone','analysis.execution_mode')
                         OR key GLOB 'analysis.side_caption_*'"""
            )
            snapshot.execute(
                "CREATE TABLE photos AS SELECT * FROM upstream.photos WHERE id IN (SELECT value FROM json_each(?))",
                (photo_ids,),
            )
            snapshot.execute(
                "CREATE TABLE libraries AS SELECT * FROM upstream.libraries WHERE id IN (SELECT library_id FROM photos)"
            )
            snapshot.execute(
                f"""CREATE TABLE photo_analysis AS SELECT * FROM upstream.photo_analysis WHERE id IN (
                       SELECT (SELECT latest.id FROM upstream.photo_analysis latest WHERE latest.photo_id=p.id
                               ORDER BY {preferred_analysis_order_sql('latest')} LIMIT 1) FROM photos p
                   )""",  # noqa: S608 -- the ranking expression is repository-owned.
            )
            snapshot.execute(
                """CREATE TABLE photo_reviews AS SELECT * FROM upstream.photo_reviews WHERE id IN (
                       SELECT (SELECT r.id FROM upstream.photo_reviews r
                               WHERE r.photo_id=p.id AND r.analysis_id IS NULL ORDER BY r.id DESC LIMIT 1) FROM photos p
                   )"""
            )
            snapshot.execute(
                "CREATE TABLE photo_locations AS SELECT * FROM upstream.photo_locations WHERE photo_id IN (SELECT id FROM photos)"
            )
            sensor = snapshot.execute("SELECT value_json FROM settings WHERE key='render.sensor_device_id'").fetchone()
            device_id = str(json.loads(sensor[0]) if sensor else "").strip()
            snapshot.execute(
                """CREATE TABLE device_power_samples AS
                   SELECT id,device_id,temperature_c,humidity_percent,recorded_at
                   FROM upstream.device_power_samples WHERE (temperature_c IS NOT NULL OR humidity_percent IS NOT NULL)
                     AND (?='' OR device_id=?)
                   ORDER BY recorded_at DESC,id DESC LIMIT 1""",
                (device_id, device_id),
            )
            snapshot.execute(
                "CREATE TABLE devices AS SELECT id,name FROM upstream.devices WHERE id IN (SELECT device_id FROM device_power_samples)"
            )
            snapshot.commit()

    def library_preview(
        self,
        settings: dict[str, Any],
        commit_context: dict[str, str],
        *,
        render_service,
        render_cache,
    ) -> dict[str, Any]:
        """Prepare in a spawn child; commit cache/result only for the lease owner."""

        context = dict(commit_context)
        arguments = dict(settings["arguments"])
        fingerprint = {**dict(settings["fingerprint"]), "preview_quantized": bool(arguments.get("quantized"))}

        def cancelled() -> bool:
            return not self.jobs.can_commit_item(
                context["job_id"],
                context["item_id"],
                context["worker_id"],
                context["idempotency_key"],
            )

        if cancelled():
            raise ProcessCallError("library preview lease lost")
        if settings.get("resolve_preview"):
            fingerprint = render_service.preview_fingerprint(
                **{key: arguments.get(key) for key in ("photo_id", "layout", "crop_x", "crop_y",
                                                       "secondary_photo_id", "orientation", "fit_mode", "profile")},
                dither=arguments.get("requested_dither"),
            )
            fingerprint["preview_quantized"] = bool(arguments.get("quantized"))
            arguments.update(render_plan=fingerprint["render_plan"],
                             effective_dither=fingerprint["render_plan"]["effective_dither"],
                             color_distance=fingerprint["render_settings"]["color_distance"],
                             dither_strength=fingerprint["render_settings"]["strength"])
        plan = arguments.get("render_plan")
        if plan is None:
            display_day = arguments.get("calendar_display_date")
            plan = render_service.resolve_render_plan(
                str(arguments["photo_id"]), layout=arguments.get("layout"), crop_x=arguments.get("crop_x"),
                crop_y=arguments.get("crop_y"), secondary_photo_id=arguments.get("secondary_photo_id"),
                orientation=arguments.get("orientation"), fit_mode=arguments.get("fit_mode"),
                profile=arguments.get("profile"), dither=arguments.get("requested_dither"),
                primary_caption=arguments.get("primary_caption"), secondary_caption=arguments.get("secondary_caption"),
                display_date=date.fromisoformat(str(display_day)) if display_day else None,
            )
            arguments["render_plan"] = plan
            fingerprint["render_plan"] = plan
        def check_snapshot(connection):
            expected = fingerprint.get("snapshot_revision")
            if expected and render_service.preview_revision(connection, plan) != expected:
                raise ValueError("RENDER-005 照片或渲染設定已變更，請重新預覽")
            font_sha = (fingerprint.get("font_version") or {}).get("sha256")
            if font_sha:
                font = render_service.fonts.resolve(str(self.settings.get("render.font_path", "")))
                if render_service.fonts.digest(font) != font_sha:
                    raise ValueError("RENDER-005 字型已變更，請重新預覽")

        with self.jobs.database.session() as connection:
            check_snapshot(connection)
        image = render_cache.get(fingerprint)
        if image is not None:
            if cancelled():
                raise ProcessCallError("library preview lease lost")
            preview_url = self.save_background_preview(image)
            result_token = preview_url.split("/")[-2]
            cached_result_path = self.result_root / result_token
            if cancelled():
                shutil.rmtree(cached_result_path, ignore_errors=True)
                raise ProcessCallError("library preview lease lost")
            return {
                "stage": "preview_completed",
                "preview_url": preview_url,
                "cache_hit": True,
            }

        prepared = self.prepared_root / uuid4().hex
        result_path: Path | None = None
        try:
            prepared.mkdir(mode=0o700, parents=True)
            snapshot_path = prepared / "render.db"
            self._preview_database_snapshot(render_service.database.path, snapshot_path, [plan])
            with closing(sqlite3.connect(snapshot_path)) as frozen:
                check_snapshot(frozen)
            if cancelled():
                raise ProcessCallError("library preview lease lost")
            child_result = self.process_boundary.call(
                _prepare_library_preview_child,
                timeout_seconds=float(settings.get("timeout_seconds", 30)),
                kwargs={
                    "settings": {
                        "arguments": arguments,
                    },
                    "database_path": str(snapshot_path),
                    "prepared_path": str(prepared),
                    "font_root": str(render_service.fonts.root),
                    "font_builtin_root": str(render_service.fonts.builtin_root),
                    "location_csv": str(render_service.locations.csv_path),
                },
                cancel_requested=cancelled,
                process_name="inktime-library-preview-child",
            )
            if cancelled():
                raise ProcessCallError("library preview lease lost")
            with Image.open(prepared / "preview.png") as opened:
                opened.load()
                image = opened.convert("RGB")
            if cancelled():
                raise ProcessCallError("library preview lease lost")
            with self.jobs.database.session() as connection:
                check_snapshot(connection)
            # Shared content-addressed entries outlive individual job leases.
            render_cache.put(fingerprint, image)
            if cancelled():
                raise ProcessCallError("library preview lease lost")
            preview_url = self.save_background_preview(image)
            result_token = preview_url.split("/")[-2]
            result_path = self.result_root / result_token
            if cancelled():
                shutil.rmtree(result_path, ignore_errors=True)
                raise ProcessCallError("library preview lease lost")
            return {
                **dict(child_result),
                "preview_url": preview_url,
                "cache_hit": False,
            }
        except Exception:
            if cancelled():
                if result_path is not None:
                    shutil.rmtree(result_path, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(prepared, ignore_errors=True)

    def dual_pair_compare(
        self, settings: dict[str, Any], commit_context: dict[str, str], *, render_service
    ) -> dict[str, Any]:
        """One frozen background job produces all four formal renderer previews."""
        context = dict(commit_context)
        def cancelled() -> bool:
            return not self.jobs.can_commit_item(
                context["job_id"], context["item_id"], context["worker_id"], context["idempotency_key"]
            )

        if cancelled():
            raise ProcessCallError("dual preview lease lost")
        prepared = self.prepared_root / uuid4().hex
        try:
            prepared.mkdir(mode=0o700, parents=True)
            snapshot_path = prepared / "render.db"
            self._preview_database_snapshot(render_service.database.path, snapshot_path, settings["plans"])
            result = self.process_boundary.call(
                _prepare_dual_pair_compare_child,
                timeout_seconds=float(settings.get("timeout_seconds", 45)),
                kwargs={
                    "settings": {
                        "plans": list(settings["plans"]),
                        "color_distance": settings["color_distance"],
                        "dither_strength": settings["dither_strength"],
                    },
                    "database_path": str(snapshot_path),
                    "prepared_path": str(prepared),
                    "font_root": str(render_service.fonts.root),
                    "font_builtin_root": str(render_service.fonts.builtin_root),
                    "location_csv": str(render_service.locations.csv_path),
                },
                cancel_requested=cancelled,
                process_name="inktime-dual-pair-preview-child",
            )
            if cancelled() or len(result["previews"]) != 4:
                raise ProcessCallError("dual preview cancelled or incomplete")
            previews = []
            token = uuid4().hex
            group = prepared / "group"
            group.mkdir(mode=0o700)
            for index, item in enumerate(result["previews"]):
                if cancelled():
                    raise ProcessCallError("dual preview lease lost")
                name = f"pair{index}"
                with Image.open(prepared / item["name"]) as opened:
                    self._atomic_png(group / f"{name}.png", opened.convert("RGB"))
                previews.append({**item, "preview_url": self._result_url(token, name)})
            with self._files.exclusive(self._files_lock):
                if cancelled():
                    raise ProcessCallError("dual preview lease lost")
                os.rename(group, self.result_root / token)
                try:
                    if cancelled():
                        raise ProcessCallError("dual preview lease lost")
                except Exception:
                    shutil.rmtree(self.result_root / token, ignore_errors=True)
                    raise
            self.cleanup()
            return {"stage": result["stage"], "previews": previews}
        finally:
            shutil.rmtree(prepared, ignore_errors=True)

    @staticmethod
    def _atomic_json(path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
        os.close(handle)
        temporary = Path(temporary_name)
        try:
            temporary.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _cached_compare(self, token: str) -> dict | None:
        metadata = self.result_root / token / "result.json"
        try:
            result = json.loads(metadata.read_text(encoding="utf-8"))
            for name in ("original", "legacy", "new"):
                with Image.open(self.result_path(token, name)) as opened:
                    opened.verify()
            if not isinstance(result, dict):
                raise ValueError("invalid renderer metadata")
        except (OSError, ValueError, json.JSONDecodeError):
            # Reads must never delete another worker's in-flight publication.
            return None
        for name in ("original", "legacy", "new"):
            result[name] = self._result_url(token, name)
        os.utime(metadata, None)
        return result

    @staticmethod
    def _palette_statistics(image: Image.Image, colors) -> list[dict]:
        colors = tuple(colors)
        if not colors:
            return []
        counts = dict.fromkeys((color.rgb for color in colors), 0)
        with image.convert("RGB") as rgb:
            histogram = rgb.getcolors(maxcolors=len(counts))
            if histogram is not None:
                counts.update({color: count for count, color in histogram if color in counts})
            else:
                # The normal preview has only palette colors. Preserve the old
                # behavior for arbitrary RGB inputs too, but retain neither an
                # image-sized pixel tuple sequence nor every distinct RGB key.
                for top in range(0, rgb.height, 64):
                    with rgb.crop((0, top, rgb.width, min(top + 64, rgb.height))) as strip:
                        # Both Pillow APIs iterate RGB tuples here; the legacy
                        # ImagingCore return annotation omits its iterator.
                        pixels = cast(
                            Iterable[tuple[int, int, int]],
                            strip.get_flattened_data() if hasattr(strip, "get_flattened_data") else strip.getdata(),
                        )
                        for pixel in pixels:
                            if pixel in counts:
                                counts[pixel] += 1
                        del pixels
        total = image.width * image.height
        return [
            {
                "name": " / ".join(c.name for c in colors if c.rgb == color.rgb),
                "rgb": list(color.rgb),
                "pixels": counts[color.rgb],
                "ratio": round(counts[color.rgb] / total, 6),
            }
            for color in {c.rgb: c for c in colors}.values()
        ]

    @staticmethod
    def _check_font(settings):
        if settings.get("font_version"):
            fonts = FontManager(Path(settings["font_root"]), Path(settings["font_builtin_root"]))
            if fonts.digest(fonts.resolve(settings["font_reference"])) != settings["font_version"]:
                raise ValueError("RENDER-005 字型已變更，請重新預覽")

    def compare(self, settings: dict) -> dict:
        self._check_font(settings)
        input_token = self._validate_token(str(settings["input_token"]))
        suffix = str(settings["input_suffix"])
        fingerprint = json.dumps(
            dict(settings["cache_fingerprint"]),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        token = sha256(fingerprint.encode("utf-8")).hexdigest()[:32]
        with self._files.exclusive(self._files_lock):
            cached = self._cached_compare(token)
        if cached is not None:
            self.delete_input(input_token, suffix=suffix)
            cached["cache_hit"] = True
            return cached
        prepared = self.prepared_root / uuid4().hex
        try:
            response = self.process_boundary.call(
                _prepare_compare_child,
                timeout_seconds=float(settings.get("timeout_seconds", 30)),
                kwargs={
                    "settings": settings,
                    "input_path": str(self.input_path(input_token, suffix=suffix)),
                    "prepared_path": str(prepared),
                },
                process_name="inktime-render-child",
            )
            response.update({name: self._result_url(token, name) for name in ("original", "legacy", "new")})
            self._check_font(settings)
            self._atomic_json(prepared / "result.json", response)
            with self._files.exclusive(self._files_lock):
                cached = self._cached_compare(token)
                if cached is not None:
                    response = {**cached, "cache_hit": True}
                    shutil.rmtree(prepared)
                else:
                    final = self.result_root / token
                    if final.exists():
                        shutil.rmtree(final)
                    prepared.replace(final)
        except Exception:
            shutil.rmtree(prepared, ignore_errors=True)
            raise
        response.update(
            {
                "original": self._result_url(token, "original"),
                "legacy": self._result_url(token, "legacy"),
                "new": self._result_url(token, "new"),
            }
        )
        self.delete_input(input_token, suffix=suffix)
        self.cleanup()
        return response

    def simulate(self, settings: dict) -> dict:
        token = self._validate_token(str(settings["input_token"]))
        suffix = str(settings["input_suffix"])
        prepared = self.prepared_root / uuid4().hex
        try:
            result = self.process_boundary.call(
                _prepare_simulator_child,
                timeout_seconds=float(settings.get("timeout_seconds", 30)),
                kwargs={
                    "settings": settings,
                    "input_path": str(self.input_path(token, suffix=suffix)),
                    "prepared_path": str(prepared),
                },
                process_name="inktime-render-child",
            )
            with self._files.exclusive(self._files_lock):
                final = self.result_root / token
                if final.exists():
                    shutil.rmtree(final)
                prepared.replace(final)
        except Exception:
            shutil.rmtree(prepared, ignore_errors=True)
            raise
        # The input lease remains live until the worker commits the job result.
        # Normal maintenance reclaims terminal inputs after the retention window.
        self.cleanup()
        result.update(
            {
                "preview": self._result_url(token, "preview"),
            }
        )
        return result

    def _commit_test_assignment(self, context, device_id, release_id, **options):
        from inktime.app.domain.rendering.release import release_metadata_guard

        operation = context["idempotency_key"]
        identity = (context["item_id"], device_id, release_id, operation)
        with release_metadata_guard(self.release_dir):
            # The durable reservation and cancel use the same SQLite writer.
            # File publication follows under the metadata lock, outside the writer.
            with self.jobs.database.transaction() as connection:
                live = connection.execute(
                    """SELECT i.id FROM job_items i JOIN jobs j ON j.id=i.job_id
                       JOIN devices d ON d.id=? AND d.enabled=1 AND d.delivery_mode='legacy_online'
                       AND d.panel_profile=? WHERE i.id=? AND i.job_id=? AND i.worker_id=?
                       AND i.idempotency_key=? AND i.status='running' AND j.status IN ('running','retrying','pausing')
                       AND julianday(i.lease_until)>julianday('now')""",
                    (device_id, options["profile_key"], context["item_id"], context["job_id"],
                     context["worker_id"], operation),
                ).fetchone()
                if not live:
                    raise ProcessCallError("test release commit lease is no longer valid")
                connection.execute(
                    "INSERT OR IGNORE INTO test_assignment_commits(item_id,device_id,release_id,operation_id) VALUES (?,?,?,?)",
                    identity,
                )
                row = connection.execute(
                    "SELECT sequence,result_json FROM test_assignment_commits WHERE item_id=? AND device_id=? "
                    "AND release_id=? AND operation_id=?", identity,
                ).fetchone()
                if not row:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                if row["result_json"]:
                    return json.loads(row["result_json"])
                if connection.execute(
                    "SELECT 1 FROM test_assignment_commits WHERE device_id=? AND sequence>?",
                    (device_id, row["sequence"]),
                ).fetchone():
                    raise ValueError("DEVICE-006 已由較新的測試指派取代")
            assignment = DeviceTestReleaseStore(self.release_dir).assign(
                device_id, release_id, operation_id=operation, **options
            )
            with self.jobs.database.transaction() as connection:
                connection.execute("UPDATE test_assignment_commits SET result_json=? WHERE sequence=?",
                                   (json.dumps(assignment), row["sequence"]))
            return assignment

    def test_release(self, settings: dict, commit_context: dict[str, str]) -> dict:
        token = self._validate_token(str(settings["input_token"]))
        suffix = str(settings["input_suffix"])
        device_id = str(settings["device_id"])
        profile_key = str(settings["profile"])
        transport = str(settings.get("transport", "custom"))
        stock_direct = transport == "stock_direct"
        prepared = self.prepared_root / uuid4().hex
        context = dict(commit_context)

        def cancelled() -> bool:
            return not self.jobs.can_commit_item(
                context["job_id"],
                context["item_id"],
                context["worker_id"],
                context["idempotency_key"],
            )

        def validate_device() -> dict:
            self._check_font(settings)
            if settings.get("operation") == "history_test_release":
                from inktime.app.services.device_releases import DeviceReleaseService
                if not DeviceReleaseService(self.jobs.database, self.release_dir).history_source_current(
                    settings["source_photo_id"], settings["photo_sha"], presentation=settings.get("content_mode")
                ):
                    raise ValueError("HISTORY-002 相片版本或資格已變更，請重新預覽")
            current = self.devices.get(device_id)
            if current is None or not bool(current["enabled"]):
                raise ValueError("DEVICE-006 找不到可用測試裝置")
            if profile_key != str(current["panel_profile"]):
                raise ValueError("DEVICE-006 測試色盤與裝置面板 Profile 不相容")
            if not stock_direct and current["delivery_mode"] == "stock_compat":
                raise ValueError("DEVICE-008 Stock 裝置請選擇官方韌體")
            if not stock_direct and str(current["delivery_mode"] or "") == "inktime_offline_schedule":
                raise ValueError("DEVICE-008 離線排程裝置尚不支援一次性 Custom 測試")
            if stock_direct and str(current["delivery_mode"] or "") != "stock_compat":
                raise ValueError("DEVICE-008 Stock 測試只能選擇 Stock 相容裝置")
            return dict(current)

        def validate_manifest_contract(manifest: dict) -> None:
            options = manifest.get("render_options")
            if (
                manifest.get("release_kind") != "device_test"
                or str(manifest.get("render_profile") or "") != profile_key
                or not isinstance(options, dict)
                or str(options.get("idempotency_key") or "")
                != context["idempotency_key"]
                or str(options.get("transport") or "") != transport
                or (options.get("stock_direct") is True) != stock_direct
                or (
                    stock_direct
                    and str(options.get("stock_direct_device_id") or "") != device_id
                )
            ):
                raise ValueError("RENDER-010 idempotent 測試 Release 與本次傳送邊界不一致")

        def prepare_preset() -> tuple[dict | None, str | None, bool | None, str | None]:
            """Prepare optional preset data without making the release depend on it."""

            if not bool(settings.get("save_preset")):
                return None, None, None, None
            try:
                configuration = dict(settings["configuration"])
                try:
                    existing = json.loads(str(self.settings.get("render.custom_photo_presets", "{}")))
                except (TypeError, ValueError, json.JSONDecodeError):
                    existing = {}
                if not isinstance(existing, dict):
                    existing = {}
                preset_id = "custom-" + sha256(context["idempotency_key"].encode("utf-8")).hexdigest()[:10]
                candidate = {
                    "id": preset_id,
                    "label": str(settings.get("preset_label", "測試後儲存")).strip()[:80] or "測試後儲存",
                    "source_preset": configuration["preset"],
                    "options": configuration["overrides"],
                    "palette": configuration["palette"],
                }
                stored = existing.get(preset_id)
                if isinstance(stored, dict):
                    return dict(stored), None, True, None
                existing[preset_id] = candidate
                encoded = json.dumps(existing, ensure_ascii=False, separators=(",", ":"))
                if len(encoded) > 50_000:
                    return candidate, None, False, "RENDER-PRESET-SIZE"
                return candidate, encoded, False, None
            except Exception:
                return None, None, False, "RENDER-PRESET-VALIDATION"

        def record_preset_warning(error_code: str, error_type: str) -> None:
            try:
                self.jobs.add_event(
                    context["job_id"],
                    "preset_warning",
                    "Test Release 已完成，但 Preset 未儲存",
                    {
                        "error_code": error_code[:64],
                        "error_type": error_type[:80],
                    },
                )
            except Exception:  # noqa: S110 -- release success cannot depend on warning I/O
                # Optional warning persistence must not fail a successful release.
                pass

        try:
            if cancelled():
                raise ProcessCallError("test release commit lease is no longer valid")
            validate_device()
            idempotency_key = context["idempotency_key"]
            manifest = self.publisher.find_device_test_by_idempotency(idempotency_key)
            created_release = False
            if manifest is None:
                prepared_result = self.process_boundary.call(
                    _prepare_test_release_child,
                    timeout_seconds=float(settings.get("timeout_seconds", 30)),
                    kwargs={
                        "settings": settings,
                        "input_path": str(self.input_path(token, suffix=suffix)),
                        "prepared_path": str(prepared),
                    },
                    cancel_requested=cancelled,
                    process_name="inktime-render-child",
                )
                if cancelled():
                    raise ProcessCallError("test release commit lease is no longer valid")
                validate_device()
                try:
                    manifest = self.publisher.publish_preencoded(
                        source_photo_id=str(
                            settings.get("source_photo_id", "device-test-upload")
                        ),
                        payload_path=prepared / "payload.bin",
                        preview_path=prepared / "preview.png",
                        profile_key=profile_key,
                        dither=str(prepared_result["dither"]),
                        color_distance=str(prepared_result["color_distance"]),
                        dither_strength=float(prepared_result["dither_strength"]),
                        linear_light=bool(prepared_result["linear_light"]),
                        palette=list(prepared_result["palette"]),
                        palette_version=str(prepared_result["palette_version"]),
                        metadata={
                            "idempotency_key": idempotency_key,
                            "preset": prepared_result["preset"],
                            "source_preset": prepared_result["source_preset"],
                            "pipeline": prepared_result["pipeline"],
                            "source_size": prepared_result["source_size"],
                            "source_sha256": str(settings.get("photo_sha", "")),
                            **({"content_mode": settings["content_mode"]} if settings.get("content_mode") else {}),
                            "history_photo_id": settings.get("source_photo_id") if settings.get("operation") == "history_test_release" else None,
                            "caption": prepared_result.get("caption", ""),
                            "font_reference": prepared_result.get("font_reference", ""),
                            "transport": transport,
                            "stock_direct": stock_direct,
                            "stock_direct_device_id": device_id if stock_direct else None,
                            "server_rendered": True,
                        },
                    )
                    created_release = True
                except FileExistsError:
                    # Another process won the same idempotent publication after
                    # our initial miss. The publisher already removed this
                    # process's unindexed Release; reuse only the validated
                    # winner rather than failing an otherwise successful job.
                    manifest = self.publisher.find_device_test_by_idempotency(
                        idempotency_key
                    )
                    if manifest is None:
                        raise
            validate_manifest_contract(manifest)
            if cancelled():
                if created_release:
                    self.publisher.discard_unassigned_device_test(
                        str(manifest["release_id"]), idempotency_key
                    )
                raise ProcessCallError("test release commit lease is no longer valid")
            if not created_release:
                validate_device()
            preset, preset_payload, preset_saved, preset_error = prepare_preset()
            if preset_payload is not None:
                try:
                    preset = self.settings.merge_render_preset(
                        preset, only_new=True,
                        changed_by=str(settings.get("created_by", "system")),
                        source_ip="background-job",
                    )
                    preset_saved = True
                except Exception as exc:
                    preset_error = "RENDER-PRESET-WRITE"
                    record_preset_warning(preset_error, type(exc).__name__)
            elif preset_error is not None:
                record_preset_warning(preset_error, "PresetValidation")
            if stock_direct:
                self.delete_input(token, suffix=suffix)
                payload_entry = payload_entry_from_manifest(manifest)
                return {
                    "release_id": manifest["release_id"],
                    "file_name": str(payload_entry["name"]),
                    "release_kind": "device_test",
                    "transport": "stock_direct",
                    "device_id": device_id,
                    "source_sha256": str(settings.get("photo_sha", "")),
                    "stock_direct": True,
                    "stock_touches_custom_queue": False,
                    "stock_touches_custom_ack": False,
                    "server_rendered": True,
                    "stage": "stock_test_release_completed",
                }
            assignment = self._commit_test_assignment(
                context, device_id, manifest["release_id"],
                profile_key=profile_key,
                delivery=str(settings["delivery"]),
                one_time=bool(settings["one_time"]),
                restore_formal=bool(settings["restore_formal"]),
            )
            self.delete_input(token, suffix=suffix)
            return {
                "release_id": manifest["release_id"],
                "release_kind": "device_test",
                "device_id": device_id,
                "delivery": assignment["delivery"],
                "one_time": assignment["one_time"],
                "restore_formal": assignment["restore_formal"],
                "formal_schedule_overwritten": False,
                "server_rendered": True,
                "saved_preset": preset if preset_saved else None,
                "preset_saved": preset_saved,
                "preset_error": preset_error,
                "stage": "device_test_completed",
            }
        finally:
            shutil.rmtree(prepared, ignore_errors=True)

    def cleanup(self) -> int:
        # Serialize input reservations/publications with a filesystem lock,
        # not SQLite's sole writer. NAS stat/unlink can take a long time.
        with self._files.exclusive(self._files_lock):
            # A dead process releases its shard fence. Only old, unbound
            # staging with no live job reference can be reclaimed.
            cutoff = (datetime.now(timezone.utc) - self.retention).isoformat()
            with self.jobs.database.session() as connection:
                expired = connection.execute(
                    "SELECT token FROM render_input_leases WHERE staged=1 AND job_id IS NULL AND created_at<? LIMIT 128",
                    (cutoff,),
                ).fetchall()
            orphan_files_removed = 0
            for row in expired:
                token = str(row[0])
                try:
                    self._validate_token(token)
                except ValueError:
                    continue
                owner = self.jobs.database.try_acquire_operation_lock("render-staging-" + token[:3])
                if owner is None:
                    continue
                try:
                    with self.jobs.database.transaction(operation="render_staging_recovery") as connection:
                        removed = connection.execute(
                            "DELETE FROM render_input_leases WHERE token=? AND staged=1 AND job_id IS NULL AND created_at<? "
                            "AND NOT EXISTS(SELECT 1 FROM jobs WHERE status NOT IN ('completed','completed_with_errors','failed','cancelled') "
                            "AND CASE WHEN json_valid(settings_json) "
                            "THEN json_extract(settings_json,'$.input_token')=? ELSE 1 END)",
                            (token, cutoff, token),
                        ).rowcount
                    if removed:
                        for suffix in SUPPORTED_IMAGE_EXTENSIONS:
                            path = self.input_root / f"{token}{suffix}"
                            if path.is_file():
                                path.unlink(missing_ok=True)
                                orphan_files_removed += 1
                finally:
                    owner.close()
            with self.jobs.database.session() as connection:
                terminal = "('completed','completed_with_errors','failed','cancelled')"
                invalid = connection.execute(
                    f"SELECT 1 FROM jobs WHERE status NOT IN {terminal} AND NOT json_valid(settings_json) LIMIT 1"  # noqa: S608
                ).fetchone()
                protected = {str(row[0]) for row in connection.execute(
                    f"SELECT json_extract(settings_json,'$.input_token') FROM jobs WHERE status NOT IN {terminal} AND json_valid(settings_json) "  # noqa: S608
                    "UNION SELECT token FROM render_input_leases WHERE staged=1"
                ) if row[0]}
                leases = connection.execute("SELECT token FROM render_input_leases WHERE staged=0").fetchall()
            if invalid:
                protected.update(self._input_file_token(path) for path in self.input_root.iterdir() if path.is_file())
            removed = self._cleanup_locked(protected)
            remaining = {self._input_file_token(path) for path in self.input_root.iterdir()}
            unused = [(str(row[0]),) for row in leases if str(row[0]) not in protected | remaining]
            if unused:
                with self.jobs.database.transaction(operation="render_input_cleanup") as connection:
                    connection.executemany("DELETE FROM render_input_leases WHERE token=? AND staged=0", unused)
            return removed + orphan_files_removed

    def _cleanup_locked(self, protected: set[str]) -> int:
        cutoff = datetime.now(timezone.utc) - self.retention
        removed = 0
        input_files = [path for path in self.input_root.iterdir() if path.is_file()]
        import logging
        import re

        for path in input_files + list(self.result_root.glob("*/*")) + list(self.prepared_root.iterdir()):
            if path.parent == self.input_root and self._input_file_token(path) in protected:
                continue
            if path.parent.parent == self.result_root and path.parent.name in protected:
                continue
            try:
                if path.is_symlink() or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) >= cutoff:
                    continue
                if path.parent == self.prepared_root:
                    if not path.is_dir() or not re.fullmatch("[0-9a-f]{32}", path.name):
                        continue
                    # A live render may still hold the private snapshot.
                    with self.jobs.database.session() as connection:
                        if connection.execute("SELECT 1 FROM job_items WHERE status='running' "
                                              "AND julianday(lease_until)>julianday('now') LIMIT 1").fetchone():
                            continue
                    shutil.rmtree(path)
                elif path.is_file():
                    path.unlink(missing_ok=True)
                else:
                    continue
                removed += 1
            except OSError:
                logging.getLogger(__name__).warning("Unable to remove stale render staging", exc_info=True)
        inputs: list[tuple[Path, float, int]] = []
        for path in self.input_root.iterdir():
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            inputs.append((path, stat.st_mtime, stat.st_size))
        inputs.sort(key=lambda item: item[1])
        input_total = sum(item[2] for item in inputs)
        input_count = len(inputs)
        for path, _modified, size in inputs:
            if input_count <= 128 and input_total <= self.max_result_bytes:
                break
            if self._input_file_token(path) in protected:
                continue
            path.unlink(missing_ok=True)
            input_total -= size
            input_count -= 1
            removed += 1
        entries: list[tuple[Path, float, int]] = []
        for directory in self.result_root.iterdir():
            if not directory.is_dir():
                continue
            files = list(directory.iterdir())
            try:
                result_modified = max((path.stat().st_mtime for path in files), default=0)
                size = sum(path.stat().st_size for path in files)
            except OSError:
                continue
            entries.append((directory, result_modified, size))
        entries.sort(key=lambda item: item[1])
        total = sum(item[2] for item in entries)
        while len(entries) > self.max_result_entries or total > self.max_result_bytes:
            directory, _modified, size = entries.pop(0)
            for path in directory.iterdir():
                path.unlink(missing_ok=True)
            directory.rmdir()
            total -= size
            removed += 1
        return removed

    def observability(self) -> dict[str, int]:
        return dict(self._metrics)

    def record_compare_cache(self, hit: bool) -> None:
        key = "compare_cache_hit" if hit else "compare_cache_miss"
        self._metrics[key] += 1
