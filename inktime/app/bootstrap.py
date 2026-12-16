from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import hmac
import logging
import secrets
import time
from typing import Literal

from inktime.app.core.locks import FcntlLockProvider, LockProvider
from inktime.app.core.logging import bind_log_context, configure_logging, log_event
from inktime.app.core.runtime_config import RuntimeConfig, resolve_runtime_config
from inktime.app.core.preflight import ProductionPreflight, run_production_preflight
from inktime.app.db import Database, backfill_photo_capture_dates, migrate
from inktime.app.db.migrations import MIGRATIONS, MigrationError
from inktime.app.domain.photos import LocationResolver, ThumbnailCache
from inktime.app.domain.rendering import AtomicReleasePublisher, FontManager
from inktime.app.repositories.auth import AuthRepository
from inktime.app.repositories.analysis_batches import AnalysisBatchRepository
from inktime.app.repositories.ai_traces import AITraceRepository
from inktime.app.repositories.devices import DeviceRepository
from inktime.app.repositories.offline_schedules import OfflineScheduleRepository
from inktime.app.repositories.photo_analysis_retention import PhotoAnalysisRetentionRepository
from inktime.app.repositories.jobs import JobRepository
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.repositories.providers import ProviderRepository
from inktime.app.repositories.render_candidates import RenderCandidateRepository
from inktime.app.repositories.resilience import ResilienceRepository
from inktime.app.repositories.reviews import ReviewRepository
from inktime.app.repositories.schedules import ScheduledTaskRepository
from inktime.app.repositories.scoring import ScoringProfileRepository
from inktime.app.repositories.settings import SecretStore, SettingsRepository
from inktime.app.repositories.usage import UsageRepository
from inktime.app.services.analysis import PhotoAnalysisService
from inktime.app.services.batch_analysis import BatchAnalysisService
from inktime.app.services.backups import BackupService
from inktime.app.services.budgets import BudgetService
from inktime.app.services.device_energy import DeviceEnergyService
from inktime.app.services.device_pairing import DevicePairingService
from inktime.app.services.device_queue_manifests import DeviceQueueManifestService
from inktime.app.services.device_releases import DeviceReleaseService
from inktime.app.services.photopainter_stock import StockCompatibilityService
from inktime.app.services.diagnostics import DiagnosticsService
from inktime.app.services.display_prepare import DisplayPreparationService
from inktime.app.services.jobs import JobService
from inktime.app.services.seasonal_analysis import SeasonalAnalysisService
from inktime.app.services.analysis_backfill import AnalysisBackfillService
from inktime.app.services.complementary_analysis import ComplementaryAnalysisService
from inktime.app.repositories.openai_backfill import OpenAIBackfillRepository
from inktime.app.repositories.analysis_backfill import AnalysisBackfillRepository
from inktime.app.repositories.seasonal_analysis import SeasonalAnalysisRepository
from inktime.app.services.notifications import DeviceNotificationService
from inktime.app.services.observability import ObservabilityService
from inktime.app.services.providers import ProviderService
from inktime.app.services.release_coordinator import ReleaseCoordinator
from inktime.app.services.render_cache import BoundedRenderCache
from inktime.app.services.render_workloads import RenderWorkloadService
from inktime.app.services.virtual_preview import VirtualPreviewStore
from inktime.app.services.rendering import RenderService
from inktime.app.services.scoring_lab import ScoringLabService
from inktime.app.services.settings_mutation import SettingsMutationService
from inktime.app.services.weather import WeatherService
from inktime.app.workers.process_boundary import KillableProcessBoundary


RuntimeRole = Literal["web", "worker", "scheduler"]
LOGGER = logging.getLogger("bootstrap")


@dataclass
class ServiceContainer:
    """Process-local services. It deliberately has no Flask dependency."""

    runtime_config: RuntimeConfig
    role: RuntimeRole
    extensions: dict[str, object]
    session_secret: str = field(repr=False)

    @property
    def job_repository(self) -> JobRepository:
        value = self.extensions["inktime_job_repository"]
        if not isinstance(value, JobRepository):
            raise TypeError("inktime_job_repository extension type mismatch")
        return value

    @property
    def job_service(self) -> JobService:
        value = self.extensions["inktime_job_service"]
        if not isinstance(value, JobService):
            raise TypeError("inktime_job_service extension type mismatch")
        return value

    @property
    def settings_repository(self) -> SettingsRepository:
        value = self.extensions["inktime_settings_repository"]
        if not isinstance(value, SettingsRepository):
            raise TypeError("inktime_settings_repository extension type mismatch")
        return value

    def close(self) -> None:
        boundary = self.extensions.get("inktime_process_boundary")
        runtime_lock = self.extensions.get("inktime_runtime_lock")
        try:
            if boundary is not None:
                boundary.shutdown()  # type: ignore[attr-defined]
        finally:
            if runtime_lock is not None:
                runtime_lock.close()  # type: ignore[attr-defined]


def _persistent_secret(runtime_config: RuntimeConfig, lock_provider: LockProvider) -> str:
    if runtime_config.testing:
        return "test-secret-not-for-production"
    import os
    import sqlite3

    if (runtime_config.data_dir / ".secret-recovery-in-progress").exists():
        raise RuntimeError("SESSION-003 主密鑰恢復尚未完成；請使用原 Recovery Bundle 完成恢復後再啟動")
    configured = os.environ.get("INKTIME_SECRET_KEY", "").strip()
    if configured:
        return configured
    path = runtime_config.data_dir / "session.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    data_root = runtime_config.data_dir.resolve()
    if path.is_symlink() or path.resolve().parent != data_root:
        raise RuntimeError("SESSION-001 session.key 必須是 data_dir 內的非符號連結檔案")
    with lock_provider.exclusive(path.with_suffix(".key.lock")):
        if path.exists():
            if path.is_symlink() or path.resolve().parent != data_root:
                raise RuntimeError("SESSION-001 session.key 必須是 data_dir 內的非符號連結檔案")
            path.chmod(0o600)
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
            raise RuntimeError("SESSION-002 session.key 為空；請還原原金鑰")
        if runtime_config.database_path.exists():
            connection = sqlite3.connect(runtime_config.database_path)
            try:
                tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("users", "devices", "secrets", "photos"):
                    if table in tables and connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():  # noqa: S608 -- fixed table allowlist.
                        raise RuntimeError("SESSION-002 既存資料缺少 session.key；請還原原金鑰或明確設定 INKTIME_SECRET_KEY")
            finally:
                connection.close()
        value = secrets.token_urlsafe(64)
        from inktime.app.core.atomic_files import write_private_bytes
        write_private_bytes(path, value.encode("utf-8"))
        return value


def _assert_master_secret_identity(database, secret: str, *, testing: bool) -> None:
    """Refuse to start when the master secret no longer matches this database.

    ``secret`` is simultaneously the Flask session key, the SecretStore Fernet
    key and the HMAC pepper behind ``devices.device_secret_hash``.  Pairing a
    restored database with a different key silently 401s every frame and makes
    every stored provider credential undecryptable, and ``_persistent_secret``
    cannot detect it because session.key is present -- just wrong.  Record a
    non-reversible fingerprint on first use and verify it from then on.
    """

    import hashlib
    import os

    if testing:
        return
    fingerprint = hashlib.sha256(
        b"inktime-master-secret-fingerprint\x00" + secret.encode("utf-8")
    ).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction(operation="master_secret_identity") as connection:
        row = connection.execute(
            "SELECT value FROM runtime_identity WHERE key='master_secret_fingerprint'"
        ).fetchone()
        stored = str(row["value"]) if row is not None else ""
        if stored and not hmac.compare_digest(stored, fingerprint):
            if os.environ.get("INKTIME_ALLOW_SECRET_ROTATION", "").strip() != "1":
                raise RuntimeError(
                    "SESSION-003 主密鑰與資料庫不符；請還原原本的 session.key "
                    "或設定 INKTIME_SECRET_KEY。確認要改用新密鑰時，"
                    "設定 INKTIME_ALLOW_SECRET_ROTATION=1；"
                    "所有裝置必須重新配對，且既有 Secret 無法解密。"
                )
            log_event(
                LOGGER,
                logging.WARNING,
                "主密鑰已輪替；裝置憑證與既有 Secret 需重新建立",
                event="master_secret_rotated",
                error_code="SESSION-003",
            )
        if stored != fingerprint:
            connection.execute(
                "INSERT INTO runtime_identity(key,value,updated_at) "
                "VALUES ('master_secret_fingerprint',?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (fingerprint, now),
            )


def bootstrap_services(
    runtime_config: RuntimeConfig | None = None,
    *,
    role: RuntimeRole,
    lock_provider: LockProvider | None = None,
    initialize_database: bool = True,
) -> ServiceContainer:
    """Build one process role from the same resolved deployment configuration."""

    config = resolve_runtime_config(runtime_config)
    locks = lock_provider or FcntlLockProvider()
    configure_logging()
    bind_log_context(process_role=role)
    started = time.perf_counter()
    log_event(
        LOGGER,
        logging.DEBUG,
        "Runtime bootstrap started",
        event="bootstrap_started",
        phase="bootstrap",
        process_role=role,
    )
    preflight = run_production_preflight(config)

    # Filesystem creation is an explicit bootstrap step, never an import side effect.
    for path in (config.data_dir, config.cache_dir, config.backup_dir, config.release_dir):
        path.mkdir(parents=True, exist_ok=True)

    database = Database(config.database_path)
    with ExitStack() as resources:
        runtime_lock = None if config.testing else resources.enter_context(
            database.acquire_runtime_lock(exclusive=False)
        )
        container = _build_service_graph(
            config, role, database, locks, preflight,
            initialize_database=initialize_database, started=started,
        )
        if runtime_lock is not None:
            container.extensions["inktime_runtime_lock"] = runtime_lock
        resources.pop_all()
        return container


def _build_service_graph(
    config: RuntimeConfig,
    role: RuntimeRole,
    database: Database,
    locks: LockProvider,
    preflight: ProductionPreflight,
    *,
    initialize_database: bool,
    started: float,
) -> ServiceContainer:
    if initialize_database:
        migrate(database, None if config.testing else config.backup_dir)
        backfill_photo_capture_dates(database)
    else:
        # Only children of an initialized worker use this path. Never run a
        # child against a stale/unrecognized schema or silently migrate it.
        with database.session() as connection:
            applied = dict(connection.execute("SELECT version,name FROM schema_migrations"))
        if applied != {item.version: item.name for item in MIGRATIONS}:
            raise MigrationError("MIGRATION-004 子程序資料庫版本與已初始化的 Worker 不一致")
    extensions: dict[str, object] = {
        "inktime_runtime_config": config,
        "inktime_database": database,
        "inktime_production_preflight": preflight,
    }
    secret = _persistent_secret(config, locks)
    _assert_master_secret_identity(database, secret, testing=config.testing)
    settings_repository = SettingsRepository(database)
    if initialize_database:
        settings_repository.ensure_defaults()
    schedule_repository = ScheduledTaskRepository(database)
    if initialize_database:
        schedule_repository.ensure_defaults(config.timezone)
    offline_schedule_repository = OfflineScheduleRepository(database)
    device_repository = DeviceRepository(database, secret)
    settings_mutation_service = SettingsMutationService(
        database,
        settings_repository,
        device_repository,
        offline_schedule_repository,
        schedule_repository,
    )
    configure_logging(settings_repository=settings_repository)

    job_repository = JobRepository(database)
    job_service = JobService(job_repository)
    secret_store = SecretStore(database, secret)
    diagnostics_service = DiagnosticsService(
        database,
        config.data_dir,
        config.cache_dir / "thumbnails",
        backup_dir=config.backup_dir, release_dir=config.release_dir,
        settings_repository=settings_repository,
    )
    notification_service = DeviceNotificationService(database, settings_repository, secret_store)
    observability_service = ObservabilityService(database, settings_repository, diagnostics_service)
    extensions.update(
        {
            "inktime_settings_repository": settings_repository,
            "inktime_settings_mutation_service": settings_mutation_service,
            "inktime_schedule_repository": schedule_repository,
            "inktime_job_repository": job_repository,
            "inktime_job_service": job_service,
            "inktime_secret_store": secret_store,
            "inktime_notification_service": notification_service,
            "inktime_diagnostics_service": diagnostics_service,
            "inktime_observability_service": observability_service,
            "inktime_backup_service": BackupService(database, config.backup_dir),
        }
    )

    device_pairing_service = DevicePairingService(
        database, secret, secret, trusted_lan=config.trusted_lan_pairing
    )
    photo_repository = PhotoRepository(database)
    provider_repository = ProviderRepository(database, secret_store)
    scoring_repository = ScoringProfileRepository(database, settings_repository)
    scoring_repository.ensure_initial()
    usage_repository = UsageRepository(database)
    ai_trace_repository = AITraceRepository(database)
    thumbnail_cache = ThumbnailCache(config.cache_dir / "thumbnails")
    budget_service = BudgetService(database, settings_repository)
    provider_service = ProviderService(provider_repository, settings_repository)
    process_boundary = KillableProcessBoundary(max_processes=config.worker_concurrency)
    from inktime.app.services.photo_location_enrichment import PhotoLocationEnrichmentService
    location_resolver = LocationResolver(Path(__file__).resolve().parents[2] / "data" / "world_cities_zh.csv")
    location_enrichment = PhotoLocationEnrichmentService(database, settings_repository, location_resolver)
    analysis_service = PhotoAnalysisService(
        photo_repository,
        usage_repository,
        thumbnail_cache,
        budget_service,
        settings_repository,
        observability_service,
        process_boundary,
        ai_trace_repository,
        location_enrichment=location_enrichment,
    )
    analysis_batch_repository = AnalysisBatchRepository(database)
    batch_analysis_service = BatchAnalysisService(
        database,
        analysis_batch_repository,
        job_repository,
        job_service,
        photo_repository,
        provider_repository,
        provider_service,
        usage_repository,
        thumbnail_cache,
        analysis_service,
        settings_repository,
        config.data_dir,
        observability_service,
        scoring_repository=scoring_repository,
    )
    font_manager = FontManager(config.data_dir / "fonts")
    release_publisher = AtomicReleasePublisher(config.release_dir)
    virtual_preview_store = VirtualPreviewStore(config.cache_dir)
    observability_service.publisher = release_publisher
    render_candidate_repository = RenderCandidateRepository(database)
    photo_analysis_retention_repository = PhotoAnalysisRetentionRepository(database)
    resilience_repository = ResilienceRepository(database)
    review_repository = ReviewRepository(database)
    device_release_service = DeviceReleaseService(database, config.release_dir)
    render_cache = BoundedRenderCache(config.cache_dir / "renderer")
    render_workload_service = RenderWorkloadService(
        config.cache_dir / "render-workloads",
        release_publisher,
        device_repository,
        config.release_dir,
        settings_repository,
        process_boundary,
        job_repository,
    )
    release_coordinator = ReleaseCoordinator(database, release_publisher)
    weather_service = WeatherService(settings_repository)
    render_service = RenderService(
        database,
        photo_repository,
        settings_repository,
        font_manager,
        release_publisher,
        render_candidate_repository,
        release_coordinator,
        location_resolver,
        weather_service,
        observability_service,
        resilience_repository,
    )
    extensions.update(
        {
            "inktime_device_repository": device_repository,
            "inktime_device_pairing_service": device_pairing_service,
            "inktime_offline_schedule_repository": offline_schedule_repository,
            "inktime_device_release_service": device_release_service,
            "inktime_stock_compatibility_service": StockCompatibilityService(device_release_service),
            "inktime_device_queue_manifest_service": DeviceQueueManifestService(
                resilience_repository,
                device_release_service,
                observability_service,
            ),
            "inktime_photo_repository": photo_repository,
            "inktime_provider_repository": provider_repository,
            "inktime_scoring_repository": scoring_repository,
            "inktime_usage_repository": usage_repository,
            "inktime_ai_trace_repository": ai_trace_repository,
            "inktime_thumbnail_cache": thumbnail_cache,
            "inktime_budget_service": budget_service,
            "inktime_provider_service": provider_service,
            "inktime_process_boundary": process_boundary,
            "inktime_analysis_service": analysis_service,
            "inktime_analysis_backfill_service": AnalysisBackfillService(
                AnalysisBackfillRepository(database), job_repository, job_service, photo_repository,
                analysis_service, settings_repository, provider_service, scoring_repository,
            ),
            "inktime_complementary_analysis_service": ComplementaryAnalysisService(
                OpenAIBackfillRepository(database), job_repository, job_service, photo_repository,
                analysis_service, settings_repository, provider_service, scoring_repository, budget_service, batch_analysis_service,
            ),
            "inktime_seasonal_analysis_service": SeasonalAnalysisService(
                SeasonalAnalysisRepository(database), job_repository, job_service, photo_repository,
                analysis_service, settings_repository, provider_service, scoring_repository,
            ),
            "inktime_analysis_batch_repository": analysis_batch_repository,
            "inktime_batch_analysis_service": batch_analysis_service,
            "inktime_scoring_lab_service": ScoringLabService(
                provider_service,
                scoring_repository,
                settings_repository,
                usage_repository,
                budget_service,
                analysis_service,
            ),
            "inktime_font_manager": font_manager,
            "inktime_location_resolver": location_resolver,
            "inktime_location_enrichment_service": location_enrichment,
            "inktime_release_publisher": release_publisher,
            "inktime_virtual_preview_store": virtual_preview_store,
            "inktime_render_candidate_repository": render_candidate_repository,
            "inktime_photo_analysis_retention_repository": photo_analysis_retention_repository,
            "inktime_resilience_repository": resilience_repository,
            "inktime_review_repository": review_repository,
            "inktime_render_cache": render_cache,
            "inktime_render_workload_service": render_workload_service,
            "inktime_release_coordinator": release_coordinator,
            "inktime_weather_service": weather_service,
            "inktime_render_service": render_service,
            "inktime_display_preparation_service": DisplayPreparationService(
                database,
                render_service,
                resilience_repository=resilience_repository,
                offline_schedule_repository=offline_schedule_repository,
            ),
        }
    )
    if role == "web":
        extensions.update(
            {
                "inktime_auth_repository": AuthRepository(database),
                "inktime_device_energy_service": DeviceEnergyService(device_repository),
                "inktime_release_reconciliation": release_coordinator.reconcile(),
            }
        )
    elif role == "scheduler":
        # Scheduler needs the photo/provider/batch graph for bounded polling,
        # but must not expose rendering or device services as a web-like graph.
        for key in (
            "inktime_font_manager",
            "inktime_location_resolver",
            "inktime_release_publisher",
            "inktime_render_candidate_repository",
            "inktime_render_cache",
            "inktime_render_workload_service",
            "inktime_weather_service",
            "inktime_render_service",
            "inktime_display_preparation_service",
            "inktime_device_repository",
            "inktime_device_release_service",
            "inktime_device_queue_manifest_service",
        ):
            extensions.pop(key, None)
    container = ServiceContainer(config, role, extensions, secret)
    log_event(
        LOGGER,
        logging.INFO,
        "Runtime service graph is ready",
        event="bootstrap_completed",
        phase="bootstrap",
        process_role=role,
        duration_ms=int((time.perf_counter() - started) * 1000),
        details={"registered_extensions": len(extensions)},
    )
    return container
