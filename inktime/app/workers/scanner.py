from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import logging
import os
from pathlib import Path, PureWindowsPath
import time
from typing import Callable, Iterable, Iterator, Sequence

from inktime.app.core.logging import log_event, should_log_sample
from inktime.app.domain.photos import PhotoPreprocessor, ThumbnailCache
from inktime.app.domain.photos.quality_policy import FEATURE_VERSION
from inktime.app.domain.photos.formats import (
    SUPPORTED_IMAGE_EXTENSIONS, UNSUPPORTED_RAW_EXTENSIONS, UNSUPPORTED_IMAGE_EXTENSIONS, MAX_SOURCE_PIXELS,
    MAX_SOURCE_EDGE, MAX_FILE_BYTES, ImageSourceError, safe_image_open, log_image_error,
)
from inktime.app.repositories.photos import (
    BatchPhotoResult,
    PhotoRepository,
    PreparedScanPhoto,
    StoredPhotoSignature,
)


SUPPORTED_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS
VIDEO_EXTENSIONS = {
    ".3gp",
    ".avi",
    ".gif",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mts",
    ".webm",
    ".wmv",
}
SCAN_MODES = {"incremental", "full", "metadata-only", "local-features-only", "manual"}
TRIGGER_SOURCES = {"manual", "api", "scheduler", "virtual-display", "test"}
LOGGER = logging.getLogger("scanner")


@dataclass(frozen=True)
class DiskPhoto:
    path: Path
    relative_path: str
    file_size: int
    modified_time: float
    changed_time: float = 0.0


def iter_media(
    root: Path, *, on_error: Callable[[OSError], None] | None = None
) -> Iterator[tuple[Path, str]]:
    """Iterative DFS: no Python recursion limit and no whole-library path list.

    Hidden user albums are valid sources. Only known NAS/system directories,
    AppleDouble sidecars and symlinks are excluded from the census.
    """
    pending = [root]
    ignored_directories = {"@eaDir", "@tmp", "#recycle", ".git", ".Trash", ".Trashes", ".snapshot", ".snapshots"}
    ignored = {name.casefold() for name in ignored_directories | {
        "@Recycle", ".@__thumb", ".stversions", "$RECYCLE.BIN", "System Volume Information",
        ".AppleDouble", ".Trash-1000", ".thumbnails", ".@__qini", ".@__thumbs",
    }}
    visited = set()
    while pending:
        directory = pending.pop()
        try:
            info = directory.lstat()
            if directory.is_symlink() or (info.st_dev, info.st_ino) in visited:
                continue
            visited.add((info.st_dev, info.st_ino))
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.casefold() not in ignored:
                                pending.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False) or entry.name.startswith("._") or entry.name in {"Thumbs.db", "desktop.ini"}:
                            continue
                        path = Path(entry.path)
                        suffix = path.suffix.lower()
                        if suffix in SUPPORTED_EXTENSIONS:
                            yield path, "image"
                        elif suffix in UNSUPPORTED_RAW_EXTENSIONS:
                            yield path, "unsupported_raw"
                        elif suffix in UNSUPPORTED_IMAGE_EXTENSIONS:
                            yield path, "unsupported_image"
                        elif suffix in VIDEO_EXTENSIONS:
                            yield path, "video"
                    except OSError as exc:
                        if on_error is not None:
                            on_error(exc)
                        else:
                            raise
        except OSError as exc:
            if on_error is not None:
                on_error(exc)
            else:
                raise


def iter_images(root: Path) -> Iterator[Path]:
    """保留既有 generator API，不建立完整 100,000 筆路徑清單。"""

    for path, media_type in iter_media(root):
        if media_type == "image":
            yield path


def _batches(values: Iterable[tuple[Path, str]], size: int) -> Iterator[list[tuple[Path, str]]]:
    batch: list[tuple[Path, str]] = []
    for value in values:
        batch.append(value)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _slices(values: Sequence, size: int) -> Iterator[Sequence]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _masked_path(relative_path: str) -> str:
    suffix = Path(relative_path).suffix.lower()[:12]
    return f"{sha256(relative_path.encode('utf-8', errors='replace')).hexdigest()[:16]}{suffix}"


def _scan_error(
    relative_path: str,
    *,
    stage: str,
    error_code: str,
    exc: BaseException,
    retryable: bool,
    photo_id: str | None = None,
) -> dict:
    return {
        "photo_id": photo_id,
        "stage": stage,
        "error_code": error_code,
        "exception_type": type(exc).__name__,
        "retryable": retryable,
        "masked_path": _masked_path(relative_path),
        "format": Path(relative_path).suffix.lower()[:12],
    }


class ScanSourceMissingError(FileNotFoundError):
    code = "SCAN-001"


class ScanSourceError(OSError):
    """A source preflight failure with a safe code for isolated workers."""

    code = "SCAN-002"


class PhotoScanner:
    def __init__(
        self, repository: PhotoRepository, preprocessor: PhotoPreprocessor, thumbnails: ThumbnailCache,
        *, location_enrichment=None,
    ) -> None:
        self.repository = repository
        self.preprocessor = preprocessor
        self.thumbnails = thumbnails
        self.location_enrichment = location_enrichment

    @staticmethod
    def _sections(
        mode: str, stored: StoredPhotoSignature | None, *, signature_changed: bool
    ) -> tuple[bool, bool]:
        force = mode == "full"
        wants_metadata = mode != "local-features-only"
        wants_local = mode != "metadata-only"
        if mode == "manual":
            wants_metadata = wants_local = True
        new_or_changed = stored is None or signature_changed or stored.lifecycle_status == "missing"
        metadata = wants_metadata and (
            force or new_or_changed or stored is None or stored.metadata_status != "complete"
        )
        local = wants_local and (
            force
            or new_or_changed
            or stored is None
            or stored.local_features_status != "complete"
            or stored.feature_version != FEATURE_VERSION
        )
        return metadata, local

    def _analyze(self, entry: DiskPhoto, *, metadata: bool, local: bool):
        # The built-in preprocessor checks header limits before decoding on
        # the same descriptor it hashes. Keep the preflight for custom overrides.
        if type(self.preprocessor) is PhotoPreprocessor:
            return self.preprocessor.analyze(
                entry.path, include_metadata=metadata, include_local_features=local,
                max_pixels=self.max_pixels, max_edge=self.max_edge_px,
            )
        if isinstance(self.preprocessor, PhotoPreprocessor):
            with safe_image_open(entry.path, max_pixels=self.max_pixels, max_edge=self.max_edge_px):
                pass
        try:
            return self.preprocessor.analyze(
                entry.path,
                include_metadata=metadata,
                include_local_features=local,
            )
        except TypeError as exc:
            # 保留既有只接受 path 的測試／外掛 preprocessor；部分模式仍要求新版介面。
            if metadata and local and "unexpected keyword argument" in str(exc):
                return self.preprocessor.analyze(entry.path)
            raise

    def scan(self, name: str, root: Path, **options) -> dict:
        canonical = root.expanduser().resolve()
        lock = self.repository.try_acquire_scan_lock(canonical)
        if lock is None:
            raise RuntimeError("SCAN-005 此照片庫已有掃描進行中，請等待原工作完成")
        try:
            self.repository.fail_interrupted_scans(canonical)
            return self._scan_locked(name, canonical, **options)
        except Exception:
            try:
                self.repository.fail_interrupted_scans(canonical)
            except Exception:
                LOGGER.exception("無法標記中斷掃描，下次取得掃描鎖時重試")
            raise
        finally:
            lock.close()  # flock releases on close or process exit; the lock file is retained.

    def _scan_locked(
        self,
        name: str,
        root: Path,
        *,
        mode: str = "incremental",
        trigger_source: str = "manual",
        build_thumbnails: bool = True,
        limit: int | None = None,
        disk_batch_size: int = 1_000,
        write_batch_size: int = 200,
        missing_threshold_ratio: float = 0.10,
        check_missing: bool = True,
        cancel_requested: Callable[[], bool] | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        progress_interval_items: int = 50,
        progress_interval_seconds: int = 300,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_pixels: int = MAX_SOURCE_PIXELS,
        max_edge_px: int = MAX_SOURCE_EDGE,
        thumbnail_capacity_check_interval: int = 5_000,
        thumbnail_max_bytes: int = 5 * 1024 * 1024 * 1024,
        thumbnail_retention_days: int = 30,
        quality_policy_settings: dict | None = None,
    ) -> dict:
        scan_started = time.monotonic()
        if mode not in SCAN_MODES:
            raise ValueError("SCAN-003 不支援的掃描模式")
        if trigger_source not in TRIGGER_SOURCES:
            raise ValueError("SCAN-004 不支援的掃描來源")
        root = root.expanduser().resolve()
        if not root.is_dir():
            raise ScanSourceMissingError("SCAN-001 照片資料夾不存在或無法讀取")
        try:
            with os.scandir(root) as entries:
                next(entries, None)
        except OSError as exc:
            raise ScanSourceError("SCAN-002 照片資料夾無法讀取") from exc

        disk_batch_size = max(100, min(int(disk_batch_size), 10_000))
        write_batch_size = max(100, min(int(write_batch_size), 2_000))
        self.max_pixels = min(MAX_SOURCE_PIXELS, max(1_000_000, int(max_pixels)))
        self.max_edge_px = min(MAX_SOURCE_EDGE, max(1_000, int(max_edge_px)))
        max_file_bytes = min(MAX_FILE_BYTES, max(1_024 * 1_024, int(max_file_bytes)))
        thumbnail_capacity_check_interval = max(1, int(thumbnail_capacity_check_interval))
        thumbnail_max_bytes = max(0, int(thumbnail_max_bytes))
        thumbnail_retention_days = max(0, int(thumbnail_retention_days))
        thumbnails_created = 0
        cancel_requested = cancel_requested or (lambda: False)
        library_id = self.repository.ensure_library(name, root)
        scan_id = self.repository.begin_scan(
            library_id,
            root,
            mode=mode,
            trigger_source=trigger_source,
            missing_threshold_ratio=missing_threshold_ratio,
        )
        log_event(
            LOGGER,
            logging.INFO,
            "Photo scan started",
            event="scan_started",
            operation_id=str(scan_id),
            operation="photo_scan",
            details={"mode": mode, "trigger_source": trigger_source},
        )
        retry_thumbnails = (
            self.repository.retryable_thumbnails(library_id, scan_id)
            if build_thumbnails and mode in {"incremental", "manual"} else set()
        )
        counts = {
            "checked": 0,
            "processed": 0,
            "skipped": 0,
            "new": 0,
            "changed": 0,
            "moved": 0,
            "restored": 0,
            "duplicates": 0,
            "inherited": 0,
            "failed": 0,
            "excluded_videos": 0,
            "unsupported_raw": 0,
            "unsupported_images": 0,
        }
        last_progress_at = time.monotonic()
        major_io_errors = 0
        walk_errors: list[dict] = []
        cancelled = False
        full_census = False

        def on_walk_error(exc: OSError) -> None:
            nonlocal major_io_errors
            major_io_errors += 1
            relative = str(getattr(exc, "filename", "walk"))
            walk_errors.append(
                _scan_error(
                    relative,
                    stage="walk",
                    error_code="SCAN-IO-002",
                    exc=exc,
                    retryable=True,
                )
            )

        def report_progress(force: bool = False) -> None:
            nonlocal last_progress_at
            now = time.monotonic()
            if progress_callback and (
                force
                or counts["checked"] % max(1, progress_interval_items) == 0
                or now - last_progress_at >= max(1, progress_interval_seconds)
            ):
                progress_callback({"scan_id": scan_id, "mode": mode, **counts})
                last_progress_at = now

        if cancel_requested():
            cancelled = True
            media: Iterable[tuple[Path, str]] = ()
        else:
            media = iter_media(root, on_error=on_walk_error)
        for media_batch in _batches(media, disk_batch_size):
            if cancel_requested():
                cancelled = True
                break
            errors: list[dict] = []
            # Presence is a census fact. Processing eligibility is separate so
            # safety-skipped files cannot be falsely reconciled as missing.
            presence_entries: list[DiskPhoto] = []
            disk_entries: list[DiskPhoto] = []
            safety_skipped: set[str] = set()
            unsupported_paths: set[str] = set()
            for path, media_type in media_batch:
                if cancel_requested():
                    cancelled = True
                    break
                if media_type in {"unsupported_raw", "unsupported_image"}:
                    counter = "unsupported_raw" if media_type == "unsupported_raw" else "unsupported_images"
                    counts[counter] += 1
                    counts["checked"] += 1
                    counts["skipped"] += 1
                    errors.append(_scan_error(path.relative_to(root).as_posix(), stage="format",
                                              error_code="IMG-UNSUPPORTED", retryable=False,
                                              exc=ValueError("此圖片格式尚未支援，未進入模型處理")))
                    if should_log_sample(counts[counter], first=1, every=0):
                        log_event(LOGGER, logging.WARNING, "掃描發現尚未支援的照片格式",
                                  event="image_source_unsupported", error_code="IMG-UNSUPPORTED",
                                  operation="photo_scan", details={"format": path.suffix.lower()})
                    continue
                if media_type == "video":
                    counts["excluded_videos"] += 1
                    continue
                if limit is not None and counts["processed"] + counts["failed"] >= limit:
                    cancelled = True
                    break
                counts["checked"] += 1
                try:
                    relative_path = path.relative_to(root).as_posix()
                    stat = path.stat()
                    entry = DiskPhoto(path, relative_path, int(stat.st_size), float(stat.st_mtime), getattr(stat, "st_ctime", 0.0))
                    presence_entries.append(entry)
                    # The reader rejects these names on all platforms. Still
                    # count a previously indexed path as present during census.
                    if "\\" in relative_path or (":" in relative_path and PureWindowsPath(relative_path).drive):
                        counts["skipped"] += 1
                        errors.append(_scan_error(
                            relative_path, stage="safety", error_code="SCAN-PATH-001",
                            exc=ValueError("照片路徑格式不支援"), retryable=False,
                        ))
                        unsupported_paths.add(relative_path)
                        continue
                    if int(stat.st_size) > max_file_bytes:
                        safety_skipped.add(relative_path)
                        counts["skipped"] += 1
                        errors.append(
                            _scan_error(
                                str(path),
                                stage="safety",
                                error_code="SCAN-SIZE-001",
                                exc=ValueError("file too large"),
                                retryable=False,
                            )
                        )
                        continue
                    disk_entries.append(entry)
                except (OSError, ValueError) as exc:
                    # 無法 stat 的既有路徑不能被當作「完整且成功的磁碟 census」。
                    # 保留單張錯誤並繼續掃描，但整次 reconciliation 必須停用。
                    major_io_errors += 1
                    counts["failed"] += 1
                    errors.append(
                        _scan_error(
                            str(path),
                            stage="stat",
                            error_code="SCAN-IO-001",
                            exc=exc,
                            retryable=getattr(exc, "retryable", isinstance(exc, OSError)),
                        )
                    )
            if cancelled:
                if errors:
                    self.repository.record_scan_errors(scan_id, errors)
                break
            signatures = self.repository.signatures_for_paths(
                library_id, [entry.relative_path for entry in presence_entries]
            )
            prepared: list[PreparedScanPhoto] = []
            classifications: dict[str, str] = {}
            seen_without_write = [signatures[path].id for path in unsupported_paths if path in signatures]
            processing_failures: list[tuple[str, bool, bool]] = []

            for relative_path in safety_skipped:
                stored = signatures.get(relative_path)
                if stored is not None:
                    # Path presence cannot prove the bytes behind the old identity.
                    processing_failures.append((stored.id, True, True))

            for entry in disk_entries:
                if limit is not None and counts["processed"] + counts["failed"] + len(prepared) >= limit:
                    break
                if cancel_requested():
                    cancelled = True
                    break
                stored = signatures.get(entry.relative_path)
                if stored and stored.lifecycle_status in {"excluded", "archived", "deleted"}:
                    seen_without_write.append(stored.id)
                    counts["skipped"] += 1
                    continue
                signature_changed = not bool(
                    stored and stored.matches(file_size=entry.file_size, modified_time=entry.modified_time)
                )
                # A replacement can preserve mtime and size. Verify bytes if
                # inode metadata changed since the prior census began. A mount
                # without ctime or a missing scan watermark requires hashing.
                if stored and not signature_changed and (
                    mode == "manual"
                    or entry.changed_time <= 0
                    or stored.seen_since <= 0
                    or entry.changed_time > stored.seen_since
                ):
                    try:
                        signature_changed = ThumbnailCache._content_sha256(entry.path) != stored.sha256
                    except (OSError, ValueError):
                        signature_changed = True
                metadata, local = self._sections(mode, stored, signature_changed=signature_changed)
                if not metadata and not local:
                    if stored is not None:
                        seen_without_write.append(stored.id)
                        if stored.id in retry_thumbnails and stored.sha256:
                            try:
                                self.thumbnails.get_or_create(entry.path, stored.sha256, 512)
                            except (MemoryError, RecursionError):
                                raise
                            except Exception as exc:
                                counts["failed"] += 1
                                errors.append(_scan_error(
                                    entry.relative_path, stage="thumbnail", exc=exc,
                                    error_code=getattr(exc, "code", "THUMB-001"),
                                    retryable=getattr(exc, "retryable", isinstance(exc, OSError)),
                                    photo_id=stored.id,
                                ))
                                continue
                    counts["skipped"] += 1
                    continue
                if stored is None:
                    classification = "new"
                elif stored.lifecycle_status == "missing":
                    classification = "restored"
                elif signature_changed:
                    classification = "changed"
                else:
                    classification = "incomplete"
                try:
                    before = entry.path.lstat()
                    if (entry.path.is_symlink() or before.st_size != entry.file_size
                            or before.st_mtime != entry.modified_time
                            or (entry.changed_time > 0 and before.st_ctime != entry.changed_time)):
                        raise OSError("掃描期間檔案已變更")
                    features = self._analyze(entry, metadata=metadata, local=local)
                    after = entry.path.lstat()
                    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
                    ):
                        raise OSError("掃描期間檔案已變更")
                    if classification == "incomplete" and stored is not None and stored.sha256 and features.sha256 != stored.sha256:
                        classification = "changed"
                    prepared.append(
                        PreparedScanPhoto(
                            entry.relative_path,
                            entry.path,
                            int(after.st_size),
                            float(after.st_mtime),
                            features,
                        )
                    )
                    classifications[entry.relative_path] = classification
                except (MemoryError, RecursionError):
                    raise
                except Exception as exc:
                    if isinstance(exc, ImageSourceError):
                        log_image_error(exc, photo_id=stored.id if stored else "",
                                        stage="preprocess", suffix=entry.path.suffix)
                    if stored is not None:
                        processing_failures.append((stored.id, metadata, local))
                    counts["failed"] += 1
                    errors.append(
                        _scan_error(
                            entry.relative_path,
                            stage="preprocess",
                            error_code=getattr(exc, "code", "SCAN-PHOTO-001"),
                            exc=exc,
                            retryable=getattr(exc, "retryable", isinstance(exc, OSError)),
                            photo_id=stored.id if stored else None,
                        )
                    )

            for seen_chunk in _slices(seen_without_write, write_batch_size):
                if cancel_requested():
                    cancelled = True
                    break
                self.repository.mark_seen_batch(scan_id, seen_chunk)
                if self.location_enrichment is not None:
                    self.location_enrichment.enrich_ids(seen_chunk)
            for failed_chunk in _slices(processing_failures, write_batch_size):
                if cancel_requested():
                    cancelled = True
                    break
                self.repository.mark_processing_failed_batch(scan_id, failed_chunk)

            for prepared_chunk in _slices(prepared, write_batch_size):
                if cancel_requested():
                    cancelled = True
                    break
                try:
                    batch_results = self.repository.apply_scan_batch(
                        library_id,
                        scan_id,
                        root,
                        prepared_chunk,
                        quality_policy_settings=quality_policy_settings,
                    )
                except Exception as exc:
                    major_io_errors += 1
                    counts["failed"] += len(prepared_chunk)
                    if should_log_sample(counts["failed"], first=3, every=500):
                        log_event(
                            LOGGER,
                            logging.ERROR,
                            "Photo scan database batch failed",
                            event="scan_batch_commit_failed",
                            error_code="SCAN-DB-001",
                            operation_id=str(scan_id),
                            operation="photo_scan",
                            failure_class=type(exc).__name__,
                            retryable=True,
                            details={"batch_items": len(prepared_chunk)},
                        )
                    existing_ids = [
                        signatures[item.relative_path].id
                        for item in prepared_chunk
                        if item.relative_path in signatures
                    ]
                    if existing_ids:
                        self.repository.mark_seen_batch(scan_id, existing_ids)
                    errors.extend(
                        _scan_error(
                            item.relative_path,
                            stage="database",
                            error_code="SCAN-DB-001",
                            exc=exc,
                            retryable=True,
                            photo_id=(
                                signatures[item.relative_path].id
                                if item.relative_path in signatures
                                else None
                            ),
                        )
                        for item in prepared_chunk
                    )
                    continue
                if self.location_enrichment is not None:
                    self.location_enrichment.enrich_ids([result.photo_id for result in batch_results])
                by_path: dict[str, BatchPhotoResult] = {
                    batch_result.relative_path: batch_result for batch_result in batch_results
                }
                for item in prepared_chunk:
                    if cancel_requested():
                        cancelled = True
                        break
                    batch_result = by_path[item.relative_path]
                    classification = classifications[item.relative_path]
                    counts["processed"] += 1
                    if batch_result.action == "moved":
                        counts["moved"] += 1
                    elif classification == "new":
                        counts["new"] += 1
                    elif classification == "changed":
                        counts["changed"] += 1
                    elif classification == "restored":
                        counts["restored"] += 1
                    counts["inherited"] += int(batch_result.inherited)
                    counts["duplicates"] += int(
                        batch_result.inherited and batch_result.action != "moved"
                    )
                    if cancel_requested():
                        cancelled = True
                        break
                    if build_thumbnails and batch_result.action != "moved":
                        try:
                            self.thumbnails.get_or_create(item.source, batch_result.sha256, 512)
                            thumbnails_created += 1
                            if thumbnails_created % thumbnail_capacity_check_interval == 0:
                                # A scan must not stat the entire thumbnail cache
                                # on every capacity probe. The scheduled cache
                                # task performs the full maintenance walk.
                                inventory = self.thumbnails.inventory(limit=5_000)
                                if sum(entry[1] for entry in inventory) > thumbnail_max_bytes * 1.10:
                                    active_hashes = self.repository.active_hashes_for(
                                        [entry[4] for entry in inventory]
                                    )
                                    self.thumbnails.cleanup(
                                        max_bytes=thumbnail_max_bytes,
                                        retention_days=thumbnail_retention_days,
                                        active_hashes=active_hashes,
                                        inventory=inventory,
                                    )
                        except Exception as exc:
                            if isinstance(exc, ImageSourceError):
                                log_image_error(exc, photo_id=batch_result.photo_id,
                                                stage="thumbnail", suffix=item.source.suffix)
                            counts["failed"] += 1
                            errors.append(
                                _scan_error(
                                    item.relative_path,
                                    stage="thumbnail",
                                    error_code=getattr(exc, "code", "THUMB-001"),
                                    exc=exc,
                                    retryable=getattr(exc, "retryable", isinstance(exc, OSError)),
                                    photo_id=batch_result.photo_id,
                                )
                            )
            if errors:
                self.repository.record_scan_errors(scan_id, errors)
            if walk_errors:
                self.repository.record_scan_errors(scan_id, walk_errors)
                walk_errors = []
            report_progress()
        else:
            full_census = True

        if walk_errors:
            self.repository.record_scan_errors(scan_id, walk_errors)
        if cancel_requested():
            cancelled = True
        if limit is not None or cancelled or not check_missing:
            full_census = False
        scan = self.repository.finish_scan(
            scan_id,
            counts=counts,
            full_census=full_census,
            cancelled=cancelled,
            major_io_errors=major_io_errors,
        )
        report_progress(force=True)
        scan_result = {
            "library_id": library_id,
            "scan_id": scan_id,
            "mode": mode,
            **counts,
            "reconciliation_status": str(scan["reconciliation_status"]),
            "candidate_missing": int(scan["candidate_missing_count"]),
            "missing_marked": int(scan["missing_marked_count"]),
            "warning_code": scan["warning_code"],
            "cancelled": bool(scan["cancelled"]),
        }
        log_event(LOGGER, logging.DEBUG, "Supported image source census", event="image_source_supported",
                  operation="photo_scan", details={"checked": counts["checked"], "processed": counts["processed"]})
        log_event(
            LOGGER,
            logging.WARNING
            if scan_result["failed"] or scan_result["cancelled"]
            else logging.INFO,
            "Photo scan completed",
            event="scan_cancelled" if scan_result["cancelled"] else "scan_completed",
            operation_id=str(scan_id),
            operation="photo_scan",
            duration_ms=int((time.monotonic() - scan_started) * 1000),
            details={
                key: scan_result[key]
                for key in (
                    "mode",
                    "checked",
                    "processed",
                    "skipped",
                    "failed",
                    "new",
                    "changed",
                    "moved",
                    "restored",
                    "duplicates",
                    "unsupported_raw",
                    "unsupported_images",
                    "excluded_videos",
                    "reconciliation_status",
                    "candidate_missing",
                    "missing_marked",
                    "warning_code",
                    "cancelled",
                )
            },
        )
        return scan_result
