from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
import signal
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from inktime.app.core.logging import configure_logging, log_event
from inktime.app.domain.jobs.settings import validate_worker_settings
from inktime.app.domain.jobs.failure_policy import (
    FailureClass,
    JobConfigurationError,
    classify_codes,
    failure_code,
)
from inktime.app.workers.job_worker import BoundedJobWorker
from inktime.app.workers.scanner import PhotoScanner
from inktime.app.domain.photos import PhotoPreprocessor
from inktime.app.domain.photos.formats import MAX_FILE_BYTES, MAX_SOURCE_PIXELS, MAX_SOURCE_EDGE
from inktime.app.services.analysis import AnalysisDisabledError, ProviderUnavailableError
from inktime.app.domain.analysis.execution_mode import permits_automatic_ai, permits_manual_ai
from inktime.app.domain.rendering.content_mode import content_mode
from inktime.app.domain.analysis.scoring import LOCAL_QUALITY_SCORE_KIND
from inktime.app.domain.rendering.adaptive_layout import InsufficientPhotoContentError


LOGGER = logging.getLogger("worker")


def _execute_job_item(app, item, *, job, settings, provider, provider_error, analysis, analysis_plan, execution, progress_items, progress_seconds, scanner_disk_batch_size, scanner_write_batch_size, scanner_missing_threshold_ratio, scanner_safety, runtime_settings, scan_cancel_requested, log_scan_progress):
    if job["kind"] == "analysis" and execution == "disabled":
        raise AnalysisDisabledError("Frozen Analysis Plan 指定完全停用；工作項目已拒絕")
    if job["kind"] == "analysis_coverage_audit":
        return app.extensions["inktime_analysis_backfill_service"].repository.reconcile(month=settings.get("month"))
    if job["kind"] == "analysis_batch_poll":
        return app.extensions["inktime_batch_analysis_service"].poll_due(limit=2)
    if job["kind"] == "analysis_batch_import":
        return app.extensions["inktime_batch_analysis_service"].import_batch(
            str(settings["batch_id"]),
            cleanup_only=bool(settings.get("cleanup_only", False)),
            replay_saved=bool(settings.get("replay_saved", False)),
        )
    if job["kind"] == "render_preview":
        operation = str(settings.get("operation", ""))
        started = time.perf_counter()
        if operation == "compare":
            result = app.extensions["inktime_render_workload_service"].compare(settings)
        elif operation == "simulate":
            result = app.extensions["inktime_render_workload_service"].simulate(settings)
        elif operation == "test_release":
            result = app.extensions["inktime_render_workload_service"].test_release(
                settings,
                {
                    "job_id": str(job["id"]),
                    "item_id": str(item["id"]),
                    "worker_id": str(item["worker_id"]),
                    "idempotency_key": str(item["idempotency_key"]),
                },
            )
        elif operation == "library_preview":
            service = app.extensions["inktime_render_service"]
            render_cache = app.extensions["inktime_render_cache"]
            result = app.extensions["inktime_render_workload_service"].library_preview(
                settings,
                {
                    "job_id": str(job["id"]),
                    "item_id": str(item["id"]),
                    "worker_id": str(item["worker_id"]),
                    "idempotency_key": str(item["idempotency_key"]),
                },
                render_service=service,
                render_cache=render_cache,
            )
        elif operation == "dual_pair_compare":
            result = app.extensions["inktime_render_workload_service"].dual_pair_compare(
                settings,
                {
                    "job_id": str(job["id"]),
                    "item_id": str(item["id"]),
                    "worker_id": str(item["worker_id"]),
                    "idempotency_key": str(item["idempotency_key"]),
                },
                render_service=app.extensions["inktime_render_service"],
            )
        elif operation == "history_test_release":
            result = app.extensions["inktime_render_workload_service"].test_release(
                settings,
                {
                    "job_id": str(job["id"]),
                    "item_id": str(item["id"]),
                    "worker_id": str(item["worker_id"]),
                    "idempotency_key": str(item["idempotency_key"]),
                },
            )
        else:
            raise ValueError("RENDER-008 不支援的背景渲染工作")
        result["render_duration_ms"] = int((time.perf_counter() - started) * 1000)
        return result
    if job["kind"] == "scan":
        source_root = Path(settings["root_path"]).resolve()
        if not source_root.is_relative_to(Path(app.extensions["inktime_runtime_config"].photo_dir).resolve()):
            raise ValueError("SCAN-003 掃描路徑必須位於照片掛載目錄內")
        scanner = PhotoScanner(
            app.extensions["inktime_photo_repository"],
            PhotoPreprocessor(),
            app.extensions["inktime_thumbnail_cache"],
            location_enrichment=app.extensions["inktime_location_enrichment_service"],
        )
        scan_result = scanner.scan(
            settings.get("library_name", "主要照片庫"),
            source_root,
            mode=str(settings.get("mode", "incremental")),
            trigger_source=str(settings.get("trigger_source", "api")),
            build_thumbnails=bool(settings.get("build_thumbnails", True)),
            disk_batch_size=int(settings.get("disk_batch_size", scanner_disk_batch_size)),
            write_batch_size=scanner_write_batch_size,
            check_missing=bool(settings.get("check_missing", True)),
            missing_threshold_ratio=float(
                settings.get("missing_threshold_percent", scanner_missing_threshold_ratio * 100)
            )
            / 100,
            cancel_requested=scan_cancel_requested,
            progress_callback=log_scan_progress,
            progress_interval_items=progress_items,
            progress_interval_seconds=progress_seconds,
            **scanner_safety,
        )
        backfill = app.extensions.get("inktime_analysis_backfill_service")
        if backfill is not None:
            backfill.repository.refresh()
            scan_result["model_coverage"] = {
                key: value for key, value in backfill.repository.status().items()
                if key in {"total", "completed", "missing", "unknown", "excluded"}
            }
        return scan_result
    if job["kind"] == "render":
        offline_prepare = settings.get("offline_prepare")
        if isinstance(offline_prepare, dict):
            return app.extensions["inktime_display_preparation_service"].prepare_device_day(
                device_id=str(offline_prepare["device_id"]),
                target_date=str(offline_prepare["target_date"]),
                created_by=str(job["created_by"] or "system"),
                expected_config_version=(
                    int(offline_prepare["config_version"])
                    if offline_prepare.get("config_version") is not None
                    else None
                ),
            )
        display_prepare = settings.get("display_prepare")
        if display_prepare is not None:
            return app.extensions["inktime_display_preparation_service"].prepare(
                display_prepare,
                created_by=str(job["created_by"] or "system"),
            )
        arguments = (
            [str(value) for value in settings.get("photo_ids", [])],
            str(job["created_by"] or "system"),
        )
        history = settings.get("history")
        if "profile_keys" in settings or "device_ids" in settings:
            kwargs = {}
            if "profile_keys" in settings:
                kwargs["profile_keys"] = [str(value) for value in settings["profile_keys"]]
            if "device_ids" in settings:
                kwargs["device_ids"] = [str(value) for value in settings["device_ids"]]
            if isinstance(history, dict):
                kwargs["history"] = history
            release = app.extensions["inktime_render_service"].publish(*arguments, **kwargs)
        else:
            if isinstance(history, dict):
                release = app.extensions["inktime_render_service"].publish(
                    *arguments, history=history
                )
            else:
                release = app.extensions["inktime_render_service"].publish(*arguments)
        return release
    if job["kind"] == "virtual_display":
        root = Path(settings["root_path"]).expanduser().resolve()
        scanner = PhotoScanner(
            app.extensions["inktime_photo_repository"],
            PhotoPreprocessor(),
            app.extensions["inktime_thumbnail_cache"],
            location_enrichment=app.extensions["inktime_location_enrichment_service"],
        )
        scan = scanner.scan(
            settings.get("library_name", "電子紙模擬照片"),
            root,
            mode="incremental",
            trigger_source="virtual-display",
            build_thumbnails=False,
            disk_batch_size=scanner_disk_batch_size,
            write_batch_size=scanner_write_batch_size,
            missing_threshold_ratio=scanner_missing_threshold_ratio,
            cancel_requested=scan_cancel_requested,
            progress_callback=log_scan_progress,
            progress_interval_items=progress_items,
            progress_interval_seconds=progress_seconds,
            **scanner_safety,
        )
        quantity = int(settings.get("quantity", 5))
        layout = str(runtime_settings.get("render.layout", "auto_photo"))
        source_limit = (
            max(20, min(int(runtime_settings.get("render.local_candidate_limit", 200)), 1000))
            if layout == "auto_photo" else quantity * (2 if layout in {"photo_pair", "photo_pair_caption"} else 1)
        )
        photo_ids = app.extensions["inktime_photo_repository"].list_existing_photo_ids(
            str(scan["library_id"]),
            root,
            limit=source_limit,
        )
        if not photo_ids:
            return {"scan": scan, "status": "completed", "stage": "virtual_no_content", "outcome": "no_content",
                    "outcome_code": "NO_ELIGIBLE_CANDIDATES",
                    "message": "投放資料夾內沒有可用圖片；這次沒有產生畫面"}
        candidate_repository = app.extensions["inktime_render_candidate_repository"]
        candidate_get = (candidate_repository.get_local if content_mode(runtime_settings) == "photo_only"
                         else candidate_repository.get)
        photo_repository = app.extensions["inktime_photo_repository"]
        for photo_id in photo_ids:
            if candidate_get(photo_id) is not None:
                continue
            photo_repository.save_analysis(
                photo_id,
                str(job["id"]),
                "local",
                "local",
                "virtual-display-local",
                app.extensions["inktime_analysis_service"]._local_result(photo_repository.get_with_path(photo_id)),
                "{}",
                score_kind=LOCAL_QUALITY_SCORE_KIND,
            )
        photo_ids = [photo_id for photo_id in photo_ids if candidate_get(photo_id) is not None]
        if not photo_ids:
            return {"scan": scan, "status": "completed", "stage": "virtual_no_content", "outcome": "no_content",
                    "outcome_code": "NO_ELIGIBLE_CANDIDATES",
                    "message": "照片尚未完成 v6 AI 安全分析；這次沒有產生虛擬畫面"}
        try:
            preview = app.extensions["inktime_render_service"].preview_virtual_display(
                photo_ids, str(settings["profile_key"]), quantity,
                app.extensions["inktime_virtual_preview_store"],
            )
        except InsufficientPhotoContentError as exc:
            return {"scan": scan, "status": "completed", "stage": "virtual_no_content", "outcome": "no_content",
                    "outcome_code": "NO_ELIGIBLE_CANDIDATES", "message": str(exc)}
        return {"scan": scan, "preview_release_id": preview["release_id"]}
    if job["kind"] == "backup":
        automatic = settings.get("source") != "manual-backup"
        path = app.extensions["inktime_backup_service"].create(automatic=automatic)
        removed = app.extensions["inktime_backup_service"].enforce_retention(
            max(0, int(settings.get("retention_days", 14)))
        ) if automatic else 0
        return {"backup": path.name, "removed": removed}
    if job["kind"] == "cleanup":
        app.extensions["inktime_virtual_preview_store"].cleanup()
        cache = app.extensions["inktime_thumbnail_cache"]
        inventory = cache.inventory()
        return cache.cleanup(
            clean_orphans=settings.get("clean_orphans", True),
            retained_lookup=app.extensions["inktime_photo_repository"].active_hashes_for,
            max_bytes=int(settings.get("max_bytes", 5 * 1024 * 1024 * 1024)),
            retention_days=int(settings.get("retention_days", 30)),
            active_hashes=app.extensions["inktime_photo_repository"].active_hashes_for(
                [entry[4] for entry in inventory]
            ),
            inventory=inventory,
        )
    if job["kind"] == "webhook":
        return app.extensions["inktime_notification_service"].deliver_one(
            int(settings["notification_id"])
        )
    expected_sha = item["analysis_content_sha256"]
    if (not expected_sha and str(job["strategy"]) != "local" and execution != "local_only"
            and not (settings.get("seasonal_analysis") or settings.get("missing_analysis_backfill"))):
        raise JobConfigurationError("舊工作缺少排隊時的照片識別。請重新選取原圖建立工作，已保存的分析仍可沿用。")
    analyze = (
        app.extensions["inktime_complementary_analysis_service"].analyze_item
        if settings.get("complementary_lane") == "openai_backfill" else
        app.extensions["inktime_analysis_backfill_service"].analyze_item if settings.get("missing_analysis_backfill") else
        app.extensions["inktime_seasonal_analysis_service"].analyze_item
        if settings.get("seasonal_analysis") else analysis.analyze_photo
    )
    return analyze(
        photo_id=item["photo_id"],
        job_id=job["id"],
        provider=provider,
        strategy=job["strategy"],
        analysis_plan=analysis_plan,
        force_ai=bool(settings.get("force_ai", False)),
        force_actor=str(job["created_by"] or "system"),
        force_recompute=bool(job["force_recompute"]),
        saved_result_only=bool(settings.get("saved_result_only", False)),
        expected_content_sha256=expected_sha,
        **({"provider_error": provider_error} if provider_error is not None else {}),
    )


def _run_local_job_item(*, config, item, context):
    from inktime.app.bootstrap import bootstrap_services

    container = bootstrap_services(config, role="worker", initialize_database=False)
    try:
        repository = container.extensions["inktime_job_repository"]

        def cancelled():
            job = repository.get(context["job"]["id"])
            return job is None or job["status"] in {"cancelled", "paused", "failed"}

        return _execute_job_item(
            container, item, **context, provider=None, provider_error=None,
            analysis=container.extensions["inktime_analysis_service"],
            runtime_settings=container.extensions["inktime_settings_repository"],
            scan_cancel_requested=cancelled, log_scan_progress=None,
        )
    finally:
        container.close()


class WorkerRunner:
    IDLE_BACKOFF_SECONDS = (15.0, 30.0, 60.0)

    def __init__(self, app, *, isolate_local: bool | None = None) -> None:
        self.app = app
        config = app.extensions.get("inktime_runtime_config")
        self.isolate_local = (not bool(getattr(config, "testing", False))) if isolate_local is None else isolate_local
        self.stop = threading.Event()
        self.current: BoundedJobWorker | None = None
        self._retry_after: dict[str, float] = {}

    def request_stop(self, *_args) -> None:
        self.stop.set()
        log_event(
            LOGGER,
            logging.INFO,
            "Worker runner shutdown requested",
            event="worker_runner_shutdown_requested",
            process_role="worker",
        )
        self.app.extensions["inktime_process_boundary"].shutdown()
        if self.current:
            self.current.request_stop(
                deadline=time.monotonic() + BoundedJobWorker.SHUTDOWN_DRAIN_SECONDS
            )

    def run_once(self, *, only_job_id: str | None = None) -> int:
        repository = self.app.extensions["inktime_job_repository"]
        # Stale lease recovery has one owner: SchedulerRunner.  A Worker only
        # claims work that Scheduler has made runnable, avoiding two processes
        # racing to requeue the same expired item.
        processed_jobs = 0
        for job in repository.iter_runnable():
            if only_job_id is not None and job["id"] != only_job_id:
                continue
            if self.stop.is_set() or job["status"] not in {"running", "retrying"}:
                continue
            # An analysis_batch Job is only a durable parent/progress record;
            # its remote work is owned by OpenAI and is never claimed here.
            if str(job["kind"]) == "analysis_batch":
                continue
            job_id = str(job["id"])
            if only_job_id is None and self._retry_after.get(job_id, 0) > time.monotonic():
                continue
            self._retry_after.pop(job_id, None)
            try:
                restart = self._run_runnable(job, repository, targeted=only_job_id is not None)
            except Exception as exc:
                if only_job_id is not None:
                    raise
                # Do not change leases or replay paid items. Only this worker's
                # automatic polling of the faulting parent is delayed.
                if len(self._retry_after) >= 1024:
                    self._retry_after.pop(next(iter(self._retry_after)))
                self._retry_after[job_id] = time.monotonic() + 30
                log_event(LOGGER, logging.ERROR, "工作執行異常，暫緩 30 秒並繼續其他工作",
                          event="worker_job_failed", job_id=job_id, failure_class=type(exc).__name__)
                continue
            if restart is not None:
                processed_jobs += 1
                if restart:
                    break
        return processed_jobs

    def _run_runnable(self, job, repository, *, targeted: bool) -> bool | None:
        """Return None for skipped jobs, otherwise whether to restart priority selection."""
        provider = None
        try:
            try:
                settings = validate_worker_settings(json.loads(job["settings_json"]))
            except (ValueError, TypeError):
                repository.fail_invalid_settings(str(job["id"]))
                return None
            backfill = self.app.extensions.get("inktime_analysis_backfill_service")
            if settings.get("missing_analysis_backfill") and backfill is not None and not backfill.can_run(str(job["id"])):
                return None
            complementary = self.app.extensions.get("inktime_complementary_analysis_service")
            if settings.get("complementary_lane") == "openai_backfill" and complementary is not None and not complementary.can_run(str(job["id"])):
                return None
            seasonal = self.app.extensions.get("inktime_seasonal_analysis_service")
            if (seasonal is not None and seasonal.settings.get("analysis.complementary_enabled", False)
                    and settings.get("seasonal_analysis") and job["created_by"] == "system"
                    and (seasonal.openai_only() or settings.get("complementary_lane") != "openrouter_daily"
                         or settings.get("target_date") != (seasonal.today() + timedelta(days=1)).isoformat())):
                repository.request_pause(str(job["id"]))
                return None
            if str(job["kind"]) == "render" and seasonal is not None:
                try:
                    if seasonal.before_render(settings, job_id=str(job["id"])):
                        return None
                except ValueError as exc:
                    # No paid request is made here. Keep the render job queued
                    # while the operator repairs Provider/configuration state.
                    log_event(LOGGER, logging.WARNING, str(exc), event="seasonal_render_waiting", job_id=job["id"])
                    return None
            try:
                analysis_plan = json.loads(job["analysis_spec_json"] or "{}") if job["kind"] == "analysis" else {}
                if not isinstance(analysis_plan, dict):
                    raise ValueError("無效的分析計畫")
                policy = analysis_plan.get("ai_execution_policy", {})
                route = analysis_plan.get("provider_route", [])
                if (not isinstance(policy, dict) or not isinstance(policy.get("execution_mode", ""), str)
                        or not isinstance(route, list) or any(not isinstance(row, dict) for row in route)):
                    raise ValueError("分析計畫的執行政策或通道無效")
            except (TypeError, ValueError):
                repository.fail_invalid_settings(str(job["id"]))
                return None
            provider_error: ProviderUnavailableError | None = None
            execution = str(
                (analysis_plan.get("ai_execution_policy") or {}).get("execution_mode", "automatic_ai")
            )
            may_build_provider = permits_automatic_ai(execution) or (
                bool(settings.get("force_ai", False)) and permits_manual_ai(execution)
            )
            if (str(job["kind"]) == "analysis" and str(job["strategy"]) != "local"
                    and may_build_provider and not settings.get("saved_result_only")):
                try:
                    provider = self.app.extensions["inktime_provider_service"].build_router(
                        analysis_plan.get("provider_route"),
                        scoring_rules=str(analysis_plan.get("scoring_rules") or ""),
                    )
                except ValueError as exc:
                    provider_error = ProviderUnavailableError(str(exc))
            analysis = self.app.extensions["inktime_analysis_service"]
            runtime_defaults = {
                "worker.progress_items": 50, "worker.progress_seconds": 300, "worker.queue_multiplier": 1,
                "analysis.concurrency": 1, "analysis.max_retries": 3, "general.timezone": "Asia/Taipei",
                "scanner.disk_batch_size": 1000, "scanner.write_batch_size": 200,
                "scanner.missing_threshold_percent": 10, "scanner.max_file_bytes": MAX_FILE_BYTES,
                "scanner.max_pixels": MAX_SOURCE_PIXELS, "scanner.max_edge_px": MAX_SOURCE_EDGE,
                "scanner.thumbnail_capacity_check_interval": 5000, "thumbnail_cache.max_bytes": 5 * 1024**3,
                "thumbnail_cache.retention_days": 30, "analysis.prefilter_enabled": True,
                "analysis.prefilter_screenshots": True, "analysis.prefilter_low_quality": True,
                "analysis.prefilter_sensitivity": "conservative", "analysis.e6_prefilter_enabled": True,
                "analysis.e6_min_score": 25, "render.content_mode": "photo_caption",
                "render.layout": "auto_photo", "render.local_candidate_limit": 200,
            }
            runtime_settings = self.app.extensions["inktime_settings_repository"].get_many(
                runtime_defaults, defaults=runtime_defaults
            )
            progress_items = int(runtime_settings.get("worker.progress_items", 50))
            progress_seconds = int(runtime_settings.get("worker.progress_seconds", 300))
            scanner_disk_batch_size = int(runtime_settings.get("scanner.disk_batch_size", 1000))
            scanner_write_batch_size = int(runtime_settings.get("scanner.write_batch_size", 200))
            scanner_missing_threshold_ratio = (
                float(runtime_settings.get("scanner.missing_threshold_percent", 10)) / 100
            )
            scanner_safety = {
                "max_file_bytes": int(runtime_settings.get("scanner.max_file_bytes", MAX_FILE_BYTES)),
                "max_pixels": int(runtime_settings.get("scanner.max_pixels", MAX_SOURCE_PIXELS)),
                "max_edge_px": int(runtime_settings.get("scanner.max_edge_px", MAX_SOURCE_EDGE)),
                "thumbnail_capacity_check_interval": int(
                    runtime_settings.get("scanner.thumbnail_capacity_check_interval", 5_000)
                ),
                "thumbnail_max_bytes": int(
                    runtime_settings.get("thumbnail_cache.max_bytes", 5 * 1024 * 1024 * 1024)
                ),
                "thumbnail_retention_days": int(runtime_settings.get("thumbnail_cache.retention_days", 30)),
                "quality_policy_settings": {
                    key: runtime_settings.get(key, default)
                    for key, default in (
                        ("analysis.prefilter_enabled", True),
                        ("analysis.prefilter_screenshots", True),
                        ("analysis.prefilter_low_quality", True),
                        ("analysis.prefilter_sensitivity", "conservative"),
                        ("analysis.e6_prefilter_enabled", True),
                        ("analysis.e6_min_score", 25),
                    )
                },
            }

            def log_progress(_processed_since_start: int, *, job_id=str(job["id"])) -> None:
                current = repository.get(job_id)
                if current is None:
                    return
                log_event(
                    LOGGER,
                    logging.INFO,
                    "工作進度更新",
                    event="job_progress",
                    job_id=job_id,
                    details={
                        "completed": int(current["completed_items"]),
                        "failed": int(current["failed_items"]),
                        "total": int(current["total_items"]),
                    },
                )

            def log_failure(
                failed_job_id: str,
                item_id: str,
                exc: Exception,
                failure_count: int,
            ) -> None:
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "工作項目處理失敗；詳細內容已寫入錯誤中心",
                    event="job_item_failed",
                    error_code=failure_code(exc),
                    job_id=failed_job_id,
                    details={"item_id": item_id, "sampled_failure_count": failure_count},
                )

            def log_scan_progress(scan: dict, *, job_id=str(job["id"])) -> None:
                if self.current is not None:
                    repository.renew_leases(job_id, self.current.worker_id)
                log_event(
                    LOGGER,
                    logging.INFO,
                    "照片掃描進度更新",
                    event="scan_progress",
                    job_id=job_id,
                    details=scan,
                )

            last_cancel_check = 0.0
            cancellation_cached = False

            def scan_cancel_requested(*, job_id=str(job["id"])) -> bool:
                nonlocal last_cancel_check, cancellation_cached
                if self.stop.is_set() or (self.current is not None and self.current.stop_event.is_set()):
                    return True
                now = time.monotonic()
                if now - last_cancel_check >= 1.0:
                    current_job = repository.get(job_id)
                    cancellation_cached = bool(current_job is None or current_job["status"] == "cancelled")
                    last_cancel_check = now
                return cancellation_cached

            def processor(
                item,
                *,
                job=job,
                settings=settings,
                provider=provider,
                provider_error=provider_error,
                analysis=analysis,
                analysis_plan=analysis_plan,
                execution=execution,
                progress_items=progress_items,
                progress_seconds=progress_seconds,
                scanner_disk_batch_size=scanner_disk_batch_size,
                scanner_write_batch_size=scanner_write_batch_size,
                scanner_missing_threshold_ratio=scanner_missing_threshold_ratio,
                scanner_safety=scanner_safety,
                runtime_settings=runtime_settings,
            ):
                local_kind = str(job["kind"]) in {
                    "scan", "render", "render_preview", "virtual_display", "backup", "cleanup"
                } or (str(job["kind"]) == "analysis" and (str(job["strategy"]) == "local" or execution == "local_only"))
                if self.isolate_local and local_kind:
                    from inktime.app.workers.process_boundary import ProcessCallError, ProcessCallTimeout

                    try:
                        return self.app.extensions["inktime_process_boundary"].call(
                            _run_local_job_item,
                            timeout_seconds=max(1, int(settings.get("timeout_seconds", 0) or 900)),
                            kwargs={"config": self.app.extensions["inktime_runtime_config"],
                                    "item": dict(item), "context": {"job": dict(job), "settings": settings, "analysis_plan": analysis_plan, "execution": execution, "progress_items": progress_items, "progress_seconds": progress_seconds, "scanner_disk_batch_size": scanner_disk_batch_size, "scanner_write_batch_size": scanner_write_batch_size, "scanner_missing_threshold_ratio": scanner_missing_threshold_ratio, "scanner_safety": scanner_safety}},
                            cancel_requested=self.stop.is_set,
                            process_name="inktime-local-job",
                        )
                    except ProcessCallTimeout as exc:
                        exc.code = "JOB-LOCAL-TIMEOUT"
                        raise
                    except ProcessCallError as exc:
                        # A graceful-shutdown cancellation is not a job failure.
                        # Every kind routed through this boundary is local and
                        # re-runnable (scan/render/backup/cleanup/local analysis),
                        # and the child was terminated before it could report, so
                        # the item must return to the queue.  Classifying it as
                        # JOB-LOCAL-FAILED made it TERMINAL_NO_RETRY, so a routine
                        # `docker stop` or NAS reboot permanently dead-lettered
                        # whatever was running.
                        if getattr(exc, "cancelled", False):
                            exc.code = "JOB-SHUTDOWN-CANCELLED"
                        elif exc.code not in {"SCAN-001", "SCAN-002"}:
                            exc.code = "JOB-LOCAL-FAILED"
                        raise
                return _execute_job_item(
                    self.app, item, job=job, settings=settings, provider=provider, provider_error=provider_error, analysis=analysis, analysis_plan=analysis_plan, execution=execution, progress_items=progress_items, progress_seconds=progress_seconds, scanner_disk_batch_size=scanner_disk_batch_size, scanner_write_batch_size=scanner_write_batch_size, scanner_missing_threshold_ratio=scanner_missing_threshold_ratio, scanner_safety=scanner_safety, runtime_settings=runtime_settings, scan_cancel_requested=scan_cancel_requested, log_scan_progress=log_scan_progress
                )

            def record_result(result: dict, *, job=job, settings=settings) -> None:
                if str(job["kind"]) != "render_preview":
                    return
                self.app.extensions["inktime_render_cache"].record_duration(
                    int(result.get("render_duration_ms", 0)), background=True
                )
                if str(settings.get("operation")) == "compare":
                    self.app.extensions["inktime_render_workload_service"].record_compare_cache(
                        bool(result.get("cache_hit"))
                    )

            def finalize_job(
                connection,
                finalized_job_id: str,
                target: str,
                *,
                job=job,
                settings=settings,
                runtime_settings=runtime_settings,
            ) -> None:
                if str(job["kind"]) == "analysis":
                    self.app.extensions[
                        "inktime_photo_repository"
                    ].refresh_dirty_libraries_for_job(
                        finalized_job_id, connection=connection
                    )
                offline_prepare = settings.get("offline_prepare")
                offline_schedules = self.app.extensions["inktime_offline_schedule_repository"]
                scheduled_task = settings.get("scheduled_task")
                if not isinstance(offline_prepare, dict) and not scheduled_task:
                    return
                codes = repository.failure_codes(finalized_job_id, connection=connection)
                outcomes = repository.outcome_codes(finalized_job_id, connection=connection)

                if isinstance(offline_prepare, dict):
                    offline_identity = {
                        "device_id": str(offline_prepare["device_id"]),
                        "target_date": str(offline_prepare["target_date"]),
                        "config_version": int(offline_prepare["config_version"]),
                    }
                    if (
                        target == "completed_with_errors"
                        and classify_codes(codes) == FailureClass.RETRYABLE
                    ):
                        offline_schedules.record_transient_exhausted(
                            **offline_identity,
                            now=datetime.now(timezone.utc),
                            connection=connection,
                        )
                    elif target == "completed":
                        offline_schedules.clear_transient_recovery(
                            **offline_identity,
                            connection=connection,
                        )

                if scheduled_task:
                    schedules = self.app.extensions["inktime_schedule_repository"]
                    task = schedules.get(str(scheduled_task), connection=connection)
                    if task is None:
                        return
                    schedule_zone = ZoneInfo(
                        str(runtime_settings.get("general.timezone", "Asia/Taipei"))
                    )
                    schedule_now = datetime.now(schedule_zone)
                    if target == "completed":
                        if outcomes and classify_codes(outcomes) == FailureClass.TERMINAL_NO_RETRY:
                            schedules.record_terminal_outcome(
                                task,
                                ",".join(outcomes),
                                schedule_now,
                                connection=connection,
                            )
                        elif codes and classify_codes(codes) == FailureClass.TERMINAL_NO_RETRY:
                            schedules.record_terminal(
                                task,
                                f"{','.join(codes)} 工作狀態：completed",
                                schedule_now,
                                connection=connection,
                            )
                        else:
                            occurrence_at = settings.get("scheduled_occurrence_at")
                            if occurrence_at:
                                schedules.record_success(
                                    task,
                                    schedule_now,
                                    scheduled_occurrence_at=str(occurrence_at),
                                    connection=connection,
                                )
                    elif target == "completed_with_errors":
                        classification = classify_codes(codes)
                        message = f"{','.join(codes) or target} 工作狀態：{target}"
                        if classification == FailureClass.TERMINAL_NO_RETRY:
                            schedules.record_terminal(
                                task, message, schedule_now, connection=connection
                            )
                        else:
                            schedules.record_retry_exhausted(
                                task, message, schedule_now, connection=connection
                            )

            self.current = BoundedJobWorker(
                repository,
                processor,
                concurrency=min(
                    int(
                        settings.get(
                            "concurrency",
                            runtime_settings["analysis.concurrency"],
                        )
                    ),
                    self.app.extensions["inktime_runtime_config"].worker_concurrency,
                ),
                queue_multiplier=int(runtime_settings.get("worker.queue_multiplier", 1)),
                max_attempts=int(
                    settings.get(
                        "max_attempts",
                        settings.get(
                            "max_retries",
                            runtime_settings["analysis.max_retries"],
                        ),
                    )
                ),
                retry_interval_seconds=(
                    int(settings["retry_interval_seconds"])
                    if settings.get("retry_interval_seconds") is not None
                    else None
                ),
                progress_interval_items=progress_items,
                progress_interval_seconds=progress_seconds,
                progress_callback=log_progress,
                error_callback=log_failure,
                result_callback=record_result,
                finalize_callback=finalize_job,
                timeout_seconds=int(settings.get("timeout_seconds", 0) or 0),
                hard_timeout=False,
            )
            log_event(
                LOGGER,
                logging.INFO,
                "開始處理工作",
                event="job_started",
                job_id=job["id"],
            )
            if not targeted:
                self.current.max_items_per_run = max(16, self.current.concurrency * 2)
            self.current.run_job(job["id"])
            finished = repository.get(job["id"])
            if finished is not None:
                level = logging.WARNING if int(finished["failed_items"]) else logging.INFO
                log_event(
                    LOGGER,
                    level,
                    "工作處理告一段落",
                    event="job_finished",
                    job_id=job["id"],
                    details={
                        "status": str(finished["status"]),
                        "completed": int(finished["completed_items"]),
                        "failed": int(finished["failed_items"]),
                        "total": int(finished["total_items"]),
                        "max_in_flight": self.current.max_observed_futures,
                        "worker_child_active": self.current.child_active,
                        "worker_child_timeout": self.current.child_timeouts,
                        "worker_child_terminated": self.current.child_terminated,
                    },
                )
            if settings.get("complementary_lane") == "openai_backfill" and complementary is not None:
                complementary.ensure()
                return True
            if settings.get("missing_analysis_backfill") and backfill is not None:
                backfill.repository.refresh()
                backfill.ensure()
                # Re-read priorities from the beginning after every small batch.
                # A keyset iterator already at priority 6 cannot see a newly
                # enqueued priority-1/2 frame job until the next run_once.
                return True
            return False
        finally:
            self.current = None
            close_provider = getattr(provider, "close", None)
            if callable(close_provider):
                close_provider()

    def run_forever(self, poll_seconds: float | None = None) -> None:
        repository = self.app.extensions["inktime_settings_repository"]
        observability = self.app.extensions.get("inktime_observability_service")
        configure_logging(settings_repository=repository)
        log_event(LOGGER, logging.INFO, "背景 Worker 已啟動", event="worker_started")
        idle_index = 0
        while not self.stop.is_set():
            try:
                processed = self.run_once()
                if observability is not None:
                    observability.heartbeat("worker")
            except Exception as exc:
                # An unexpected error must not take the container down: Docker
                # restarts it, it claims the same poison job, and the queue is
                # blocked by a crash loop.  Mirror SchedulerRunner.run_forever:
                # log with a stable code and recover after a bounded delay.
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "Worker 主迴圈發生未預期錯誤；將以有界延遲恢復",
                    event="worker_loop_failed",
                    error_code="JOB-005",
                    failure_class=type(exc).__name__,
                    details={"error_type": exc.__class__.__name__},
                )
                self.stop.wait(30)
                idle_index = 0
                continue
            if processed == 0:
                configure_logging(settings_repository=repository)
                # Idle polling is deliberately adaptive: a quiet NAS wakes at
                # 15s, then backs off to 30/60s and stays capped there.  Any completed Job
                # resets the cursor so manual work remains responsive.
                configured = (
                    float(poll_seconds)
                    if poll_seconds is not None
                    else float(repository.get("worker.poll_seconds", 15))
                )
                wait_seconds = max(
                    self.IDLE_BACKOFF_SECONDS[idle_index],
                    min(max(1.0, configured), self.IDLE_BACKOFF_SECONDS[-1]),
                )
                self.stop.wait(wait_seconds)
                idle_index = min(idle_index + 1, len(self.IDLE_BACKOFF_SECONDS) - 1)
            else:
                idle_index = 0
        log_event(LOGGER, logging.INFO, "背景 Worker 已停止", event="worker_stopped")

    def run_drain(self) -> int:
        """處理目前可執行的 Queue 後退出，不進入閒置輪詢。"""
        processed = 0
        while not self.stop.is_set():
            count = self.run_once()
            processed += count
            if count == 0:
                return processed
        return processed


def main() -> None:
    parser = argparse.ArgumentParser(description="InkTime 背景 Worker")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="單次檢查後結束")
    mode.add_argument("--drain", action="store_true", help="處理目前 Queue 後結束")
    args = parser.parse_args()
    from inktime.app.bootstrap import bootstrap_services
    from inktime.app.core.runtime_config import resolve_runtime_config

    container = bootstrap_services(resolve_runtime_config(), role="worker")
    runner = WorkerRunner(container)
    signal.signal(signal.SIGTERM, runner.request_stop)
    signal.signal(signal.SIGINT, runner.request_stop)
    try:
        if args.once:
            runner.run_once()
        elif args.drain:
            runner.run_drain()
        else:
            runner.run_forever()
    finally:
        container.close()


if __name__ == "__main__":
    main()
