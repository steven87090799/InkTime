from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import time
import threading
from uuid import uuid4
from typing import Any, Callable

from inktime.app.repositories.analysis_eligibility import content_only_exclusion
from inktime.app.core.paths import safe_join
from inktime.app.core.logging import log_event
from inktime.app.domain.jobs.failure_policy import JobConfigurationError
from inktime.app.domain.analysis import (
    AnalysisValidationError,
    SCHEMA_VERSION,
    build_analysis_plan,
    canonical_json,
    fingerprint,
    normalize_analysis_plan,
    normalize_reasoning_effort,
    validate_analysis_result,
)
from inktime.app.domain.analysis.plan import FULL_ANALYSIS_TOKEN_CAP as FULL_ANALYSIS_TOKEN_CAP, analysis_output_token_cap, stored_analysis_fingerprint
from inktime.app.domain.analysis.content_filter import CONTENT_FILTER_SWITCHES
from inktime.app.domain.analysis.captions import OBSERVATION_PROMPT_VERSION, observation_caption_enabled
from inktime.app.domain.analysis.json_repair import extract_json_value
from inktime.app.domain.analysis.execution_mode import (
    execution_mode,
    permits_automatic_ai,
    permits_manual_ai,
)
from inktime.app.domain.analysis.scoring import (
    normalize_scoring_rules,
    LOCAL_QUALITY_SCORE_KIND,
    SEMANTIC_SCORE_KIND,
    ranking_components,
    resolve_score_kind,
)
from inktime.app.domain.analysis.schema import DEFAULT_SIDE_CAPTION_MAX_CHARS, normalize_caption_controls, validate_model_response
from inktime.app.domain.photos import ThumbnailCache
from inktime.app.domain.photos.formats import assert_source_content
from inktime.app.domain.photos.quality_policy import (
    FEATURE_VERSION,
    evaluate_local_quality,
    is_confirmed_screenshot,
    local_candidate_score,
)
from inktime.app.providers.base import compatible_rejection_confirmed
from inktime.app.providers.base import ProviderResponse, Usage, VisionAttemptState, VisionProvider, request_definitely_not_sent
from inktime.app.providers.base import assert_complete_response, provider_process_timeout, openai_request_rejected
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.repositories.settings import SettingsRepository
from inktime.app.repositories.usage import UsageRepository
from inktime.app.repositories.billable_operations import (
    BillableOperationRepository,
    SavedModelResultAvailableError,
    UnreconciledOperationError,
    paid_operation_lock_name,
)
from inktime.app.repositories.model_evidence import ModelReceiptReadError, read_saved_transport, validate_saved_transport
from inktime.app.services.budgets import BudgetService
from inktime.app.services.usage_tracking import record_failed_unknown_usage
from inktime.app.services.usage_periods import usage_periods




class CacheReservationLost(TimeoutError):
    """Another worker owns this request. Do not fall back to another provider."""


class AnalysisDisabledError(RuntimeError):
    """Frozen disabled jobs must never create a new analysis record."""

    code = "ANALYSIS-DISABLED"


PROMPT_VERSION = OBSERVATION_PROMPT_VERSION
# The compact response still needs enough headroom to complete
# strict JSON without truncation.
LOGGER = logging.getLogger("analysis")


class ProviderUnavailableError(ValueError):
    code = "VLM-008"


def _unknown_visual_orientation() -> dict:
    """Local-only results deliberately have no authoritative orientation advice."""
    return {
        "rotation_cw": None,
        "confidence": 0.0,
        "ambiguous": True,
        "evidence": ["insufficient_visual_cues"],
    }


class PhotoAnalysisService:
    def __init__(
        self,
        photos: PhotoRepository,
        usage: UsageRepository,
        thumbnails: ThumbnailCache,
        budgets: BudgetService | None = None,
        settings: SettingsRepository | None = None,
        observability=None,
        process_boundary=None,
        ai_traces=None,
        location_enrichment=None,
    ) -> None:
        self.photos = photos
        self.usage = usage
        self.thumbnails = thumbnails
        self.budgets = budgets
        self.settings = settings or (budgets.settings if budgets else None)
        self.observability = observability
        self.process_boundary = process_boundary
        self.ai_traces = ai_traces
        self.location_enrichment = location_enrichment
        self._candidate_sets: dict[tuple[str, int], frozenset[str]] = {}
        self._candidate_lock = threading.Lock()

    def _trace_write(self, method: str, *args, **kwargs):
        """Trace persistence is never allowed to alter production control flow."""

        if self.ai_traces is None:
            return None
        try:
            if self.settings is not None and not bool(
                self.settings.get("observability.ai_trace_enabled", True)
            ):
                return None
            return getattr(self.ai_traces, method)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 -- intentionally fail-open telemetry
            LOGGER.warning("AI Trace 寫入失敗，production 分析維持原結果：%s", type(exc).__name__)
            return None

    def _activity(self, severity: str, event: str, message: str, **fields) -> None:
        level = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL,
        }.get(str(severity).upper(), logging.INFO)
        safe_details = {
            key: fields[key]
            for key in (
                "cache_hit",
                "count",
                "schema_kind",
                "status",
                "strategy",
                "vision_started",
                "request_started",
                "ambiguous",
            )
            if key in fields
        }
        # Pass raw values into the fail-open logging boundary. Converting a
        # provider-supplied diagnostic value here must not affect persistence.
        log_event(
            LOGGER,
            level,
            message,
            event=event,
            trace_id=fields.get("trace_id", ""),
            job_id=fields.get("job_id", ""),
            photo_id=fields.get("photo_id", ""),
            provider=fields.get("provider", ""),
            provider_id=fields.get("provider_id", ""),
            model=fields.get("model", ""),
            stage=fields.get("stage", ""),
            error_code=fields.get("error_code", ""),
            failure_class=fields.get("failure_class", ""),
            retryable=fields.get("retryable", False),
            ambiguous=fields.get("ambiguous", False),
            duration_ms=fields.get("duration_ms", 0),
            details=safe_details,
        )
        if self.observability is not None:
            self.observability.record(severity, "analysis", event, message, **fields)

    def _caption_controls(self) -> dict:
        settings = self.settings
        if settings is None:
            return normalize_caption_controls({"side_caption_max_chars": DEFAULT_SIDE_CAPTION_MAX_CHARS})
        return normalize_caption_controls({
            "side_caption_min_chars": int(settings.get("analysis.side_caption_min_chars", 1)),
            "side_caption_max_chars": int(settings.get("analysis.side_caption_max_chars", DEFAULT_SIDE_CAPTION_MAX_CHARS)),
            "side_caption_custom_rules": str(
                settings.get("analysis.side_caption_custom_rules", "")
            ),
        })

    def build_plan(self, *, strategy: str, provider_route: list[dict], scoring_profile_id: str) -> dict:
        """Build the sole server-authoritative non-secret Analysis Plan."""
        if self.settings is None:
            raise RuntimeError("分析設定尚未初始化")
        settings = self.settings
        controls = self._caption_controls()
        prompt_version = self._prompt_version(controls)
        prefilter = {
            "enabled": bool(settings.get("analysis.prefilter_enabled", True)),
            "screenshots_enabled": bool(settings.get("analysis.prefilter_screenshots", True)),
            "low_quality_enabled": bool(settings.get("analysis.prefilter_low_quality", True)),
            "sensitivity": str(settings.get("analysis.prefilter_sensitivity", "conservative")),
            "e6_enabled": bool(settings.get("analysis.e6_prefilter_enabled", True)),
            "e6_min_score": float(settings.get("analysis.e6_min_score", 25)),
        }
        execution_policy = {
            "execution_mode": execution_mode(settings),
            "ai_mode": str(settings.get("analysis.ai_mode", "top_candidates")),
            "top_n": int(settings.get("analysis.ai_top_n", 50)),
            "daily_photo_limit": int(settings.get("analysis.ai_daily_photo_limit", 0)),
            "monthly_photo_limit": int(settings.get("analysis.ai_monthly_photo_limit", 0)),
        }
        from inktime.app.domain.analysis.plan import effective_analysis_model
        analysis_model = effective_analysis_model(settings)
        effort = "none"
        # Only new Responses routes expose an independent effort. Historical
        # route/plan shapes and the OpenRouter scoring contract remain stable.
        if provider_route and "reasoning_effort" in provider_route[0]:
            effort = normalize_reasoning_effort(provider_route[0]["reasoning_effort"])
            analysis_model = str(provider_route[0].get("model") or analysis_model)
        return build_analysis_plan(
            strategy=strategy,
            provider_route=provider_route,
            low_model=str(settings.get("model.low_model", "low-cost-vision")),
            high_model=analysis_model,
            stage_two_threshold=float(settings.get("analysis.stage_two_threshold", 65)),
            scoring_profile_id=scoring_profile_id,
            caption_controls=controls,
            prompt_version=prompt_version,
            high_image_max_side=int(
                settings.get("analysis.image_max_side", settings.get("analysis.high_image_max_side", 1024))
            ),
            prefilter=prefilter,
            execution_policy=execution_policy,
            scoring_rules=normalize_scoring_rules(settings.get("analysis.scoring_rules", "")),
            reasoning_effort=effort,
            repair_policy={"enabled": False},
        )

    @staticmethod
    def _prompt_version(caption_controls: dict | None) -> str:
        if not caption_controls:
            return PROMPT_VERSION
        fingerprint = hashlib.sha256(
            json.dumps(caption_controls, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:16]
        return f"{PROMPT_VERSION}-caption-{fingerprint}"

    @staticmethod
    def _local_result(photo, *, schema_version: int = SCHEMA_VERSION) -> dict:
        result = {
            "schema_version": schema_version,
            "types": ["截圖" if is_confirmed_screenshot(photo) else "其他"],
            "memory_score": 0.0, "visual_score": 0.0,
            "special_level": 0,
            "side_caption": "畫面把此刻收好了。",
            "content_filter": {code: {"detected": False, "confidence": 0.0} for code in CONTENT_FILTER_SWITCHES},
            "visual_orientation": _unknown_visual_orientation(),
        }
        if schema_version >= 6:
            result["display_exclusion"] = {"category": "none", "confidence": 0.0}
        return result

    @staticmethod
    def _local_quality(photo) -> float:
        return local_candidate_score(photo, evaluation=evaluate_local_quality(photo, settings={"analysis.e6_prefilter_enabled": False}))

    def prefilter_snapshot(self, photo, *, policy_settings: dict | None = None) -> dict:
        policy_settings = policy_settings or {
            key: self.settings.get(key, default) if self.settings is not None else default
            for key, default in (
                ("analysis.prefilter_enabled", True),
                ("analysis.prefilter_screenshots", True),
                ("analysis.prefilter_low_quality", True),
                ("analysis.prefilter_sensitivity", "conservative"),
                ("analysis.e6_prefilter_enabled", True),
                ("analysis.e6_min_score", 25),
            )
        }
        policy = evaluate_local_quality(dict(photo), settings=policy_settings)
        labels = {
            "screenshot_strong": "明確截圖證據",
            "screenshot_mixed_signal": "疑似截圖（多重信號）",
            "screenshot_score": "截圖信號分數",
            "screenshot_independent_signals": "截圖獨立信號",
            "document_token_with_evidence": "文件或掃描證據",
            "severe_blur": "嚴重模糊或失焦",
            "suspected_blur": "疑似模糊",
            "short_edge_under_240": "解析度過低（短邊）",
            "tiny_empty": "極小且近乎空白",
            "small_compressed": "小型壓縮檔",
            "extreme_exposure_low_contrast": "極端曝光且低對比",
            "exposure_low_priority": "曝光比例偏高",
            "social_export": "社群平台轉存",
        }
        sensitivity_labels = {
            "conservative": "保守模式",
            "balanced": "平衡模式",
            "aggressive": "積極模式",
        }
        decision_labels = {
            "auto_excluded": "自動排除",
            "disabled": "預篩選停用",
            "protected": "人工保護，繼續保留",
            "low_priority": "保留（疑似品質問題）",
            "pass": "通過預篩選",
        }
        reason_labels = {
            "passed": "沒有命中需要處理的規則",
            "screenshot": "判定為截圖",
            "resolution_too_low": "照片解析度過低",
            "document_or_receipt": "判定為文件或收據",
            "severe_blur": "照片嚴重模糊或失焦",
            "tiny_nearly_blank": "檔案過小且畫面近乎空白",
            "extreme_exposure_low_contrast": "曝光極端且對比不足",
            "suspected_blur": "照片可能模糊",
            "small_compressed": "檔案尺寸過小或壓縮明顯",
            "exposure_low_priority": "曝光比例偏高",
            "social_export": "疑似社群平台轉存",
        }
        evidence = policy["evidence"]
        thresholds = policy["thresholds"]
        values = {
            "screenshot_strong": f"{evidence['screenshot_likelihood']:.2f}",
            "screenshot_mixed_signal": (
                f"{evidence['screenshot_likelihood']:.2f}／{evidence['screenshot_independent_signals']} 項信號"
            ),
            "document_token_with_evidence": "是" if evidence["checks"]["document_token_with_evidence"] else "否",
            "severe_blur": f"模糊 {evidence['blur']:.2f}／對比 {evidence['contrast']:.2f}",
            "suspected_blur": f"模糊 {evidence['blur']:.2f}／對比 {evidence['contrast']:.2f}",
            "short_edge_under_240": f"{evidence['short_edge']} px",
            "tiny_empty": f"{evidence['file_size']} bytes／對比 {evidence['contrast']:.2f}",
            "small_compressed": f"{evidence['file_size']} bytes",
            "extreme_exposure_low_contrast": (
                f"{max(evidence['overexposed_ratio'], evidence['underexposed_ratio']) * 100:.2f}%／"
                f"對比 {evidence['contrast']:.2f}"
            ),
            "exposure_low_priority": (
                f"{max(evidence['overexposed_ratio'], evidence['underexposed_ratio']) * 100:.2f}%"
            ),
            "social_export": "是" if evidence["checks"]["social_export"] else "否",
        }
        check_thresholds = {
            "screenshot_strong": "明確檔名／軟體證據，或機率 ≥ 0.95",
            "screenshot_mixed_signal": (
                f"機率 ≥ {thresholds['screenshot_score']:.2f} 且獨立信號 ≥ "
                f"{thresholds['screenshot_signals']}"
            ),
            "document_token_with_evidence": "檔名詞與掃描器／無相機資料",
            "severe_blur": f"模糊 < {thresholds['severe_blur'][0]} 且對比 < {thresholds['severe_blur'][1]}",
            "suspected_blur": (
                f"模糊 < {thresholds['suspected_blur'][0]} 且對比 < {thresholds['suspected_blur'][1]}"
            ),
            "short_edge_under_240": f"< {thresholds['short_edge']} px",
            "tiny_empty": "< 4096 bytes 且對比 < 8",
            "small_compressed": "< 10240 bytes（非 PNG/BMP）",
            "extreme_exposure_low_contrast": "曝光 ≥ 92% 且對比 < 8",
            "exposure_low_priority": f"曝光 ≥ {thresholds['exposure_low_priority'] * 100:.0f}%",
            "social_export": "社群軟體或常見輸出尺寸",
        }
        screenshot_checks = {"screenshot_strong", "screenshot_mixed_signal"}
        checks = [
            {
                "key": key,
                "label": labels.get(key, key),
                "value": values.get(key, "—"),
                "threshold": check_thresholds.get(key, "—"),
                "hit": bool(hit),
                "mandatory": key == "screenshot_strong",
                "enabled": key == "screenshot_strong" or (bool(policy_settings["analysis.prefilter_enabled"]) and bool(
                    policy_settings["analysis.prefilter_screenshots"]
                    if key in screenshot_checks
                    else policy_settings["analysis.prefilter_low_quality"]
                )),
            }
            for key, hit in policy["evidence"]["checks"].items()
        ]
        enabled_hits = [check for check in checks if check["enabled"] and check["hit"]]
        return {
            "enabled": bool(policy_settings["analysis.prefilter_enabled"]),
            "sensitivity": policy["sensitivity"],
            "feature_version": policy["feature_version"],
            "policy_version": policy["policy_version"],
            "decision": policy["decision"],
            "excluded": policy["decision"] == "auto_excluded",
            "primary_reason": policy["primary_reason"],
            "matched_checks": policy["matched_checks"],
            "thresholds": policy["thresholds"],
            "evidence": policy["evidence"],
            "checks": checks,
            "defect_count": len(enabled_hits),
            "favorite_bypass": policy["decision"] == "protected",
            "sensitivity_label": sensitivity_labels.get(policy["sensitivity"], policy["sensitivity"]),
            "decision_label": decision_labels.get(policy["decision"], policy["decision"]),
            "reason_label": reason_labels.get(policy["primary_reason"], policy["primary_reason"]),
            "summary": decision_labels.get(policy["decision"], policy["decision"]),
        }

    def _prefilter_result(self, photo, *, policy_settings: dict | None = None,
                          schema_version: int = SCHEMA_VERSION) -> dict | None:
        evaluation = self.prefilter_snapshot(photo, policy_settings=policy_settings)
        if not evaluation["excluded"]:
            return None

        return self._local_result(photo, schema_version=schema_version)

    def _ensure_e6_suitability(self, photo_id: str, photo, source: Path):
        # E6 is a bounded Scanner feature.  Analysis must not reopen the
        # original image merely to backfill an old row.
        return photo

    def _ai_mode(self, execution_policy: dict | None = None) -> str:
        if execution_policy:
            return str(execution_policy.get("ai_mode", "top_candidates"))
        return str(self.settings.get("analysis.ai_mode", "top_candidates")) if self.settings else "legacy"

    def _allow_ai_for_photo(
        self, photo_id: str, *, force_ai: bool, execution_policy: dict | None = None, job_id: str | None = None
    ) -> bool:
        execution = str(
            (execution_policy or {}).get("execution_mode")
            or (execution_mode(self.settings) if self.settings is not None else "automatic_ai")
        )
        if self.settings is not None and hasattr(self.settings, "get_many"):
            live = execution_mode(self.settings.get_many(
                ["analysis.execution_mode", "analysis.ai_mode", "analysis.prefilter_enabled"], fresh=True,
            ))
            if not (permits_manual_ai(live) if force_ai else permits_automatic_ai(live)):
                return False
        if force_ai:
            return permits_manual_ai(execution)
        if not permits_automatic_ai(execution):
            return False
        mode = self._ai_mode(execution_policy)
        if mode == "off":
            return False
        if mode == "on_demand":
            return False
        if mode == "top_candidates":
            limit = int((execution_policy or {}).get("top_n", 50))
            if job_id is None:
                return self.photos.is_top_candidate(photo_id, limit)
            key = (job_id, max(1, min(limit, 10_000)))
            with self._candidate_lock:
                if key not in self._candidate_sets:
                    if len(self._candidate_sets) >= 8:
                        self._candidate_sets.pop(next(iter(self._candidate_sets)))
                    self._candidate_sets[key] = frozenset(self.photos.eligible_photo_ids(limit=key[1]))
                return photo_id in self._candidate_sets[key]
        return mode in {"eligible", "full_library", "legacy"}

    def _photo_limits_reached(self, execution_policy: dict | None = None) -> bool:
        if self.settings is None:
            return False
        policy = execution_policy or {}
        return self.photos.ai_limit_reached(
            daily_limit=int(
                policy.get("daily_photo_limit", self.settings.get("analysis.ai_daily_photo_limit", 0))
            ),
            monthly_limit=int(
                policy.get("monthly_photo_limit", self.settings.get("analysis.ai_monthly_photo_limit", 0))
            ),
            periods=usage_periods(str(self.settings.get("general.timezone", "Asia/Taipei"))),
        )

    def _score_result(
        self,
        result: dict,
        photo,
    ) -> dict:
        result["local_quality_score"] = self._local_quality(photo)
        result.update(ranking_components(result, favorite=bool(photo["favorite"])))
        result["local_score"] = result["local_quality_score"]
        result["semantic_score"] = result["base_ranking_score"]
        return result

    def _save_result(
        self,
        *,
        photo_id: str,
        job_id: str | None,
        stage: str,
        provider: str,
        model: str,
        result: dict,
        raw: str,
        photo,
        scoring_version_id: str | None,
        schema_kind: str,
        score_kind: str | None = None,
        prompt_version: str = PROMPT_VERSION,
        analysis_fingerprint: str | None = None,
        analysis_spec_json: str | None = None,
        vision_request_fingerprint: str | None = None,
        vision_input_spec_json: str | None = None,
        prefilter_evaluation: dict | None = None,
        analysis_source: str = "direct",
        connection=None,
    ) -> dict:
        score_kind = resolve_score_kind(score_kind, provider=provider, stage=stage)
        ranked = self._score_result(result, photo)
        semantic_available = score_kind == SEMANTIC_SCORE_KIND
        ranked["score_kind"] = score_kind
        ranked["semantic_scores_available"] = semantic_available
        if not semantic_available:
            ranked["ranking_score"] = None
            ranked["base_ranking_score"] = None
            ranked["final_ranking_score"] = None
            ranked["semantic_score"] = None
        self.photos.save_analysis(
            photo_id,
            job_id,
            stage,
            provider,
            model,
            ranked,
            raw,
            analysis_source,
            ranking_score=ranked["ranking_score"],
            scoring_version_id=scoring_version_id,
            schema_kind=schema_kind,
            score_kind=score_kind,
            local_score=ranked["local_score"],
            semantic_score=ranked["semantic_score"],
            base_ranking_score=ranked["base_ranking_score"],
            final_ranking_score=ranked["final_ranking_score"],
            prompt_version=prompt_version,
            analysis_fingerprint=analysis_fingerprint,
            analysis_spec_json=analysis_spec_json,
            vision_request_fingerprint=vision_request_fingerprint,
            vision_input_spec_json=vision_input_spec_json,
            prefilter_evaluation=prefilter_evaluation,
            expected_content_sha256=str(photo["sha256"] or ""),
            connection=connection,
        )
        if self.location_enrichment is not None and provider != "local":
            self.location_enrichment.save_visual_landmark(photo, raw, connection=connection)
        self._activity(
            "DEBUG",
            "photo_analysis_completed",
            "照片分析完成",
            job_id=job_id,
            photo_id=photo_id,
            stage=stage,
            trace_id=prompt_version,
        )
        return ranked

    @staticmethod
    def _request_was_consumed(
        error: Exception,
        *,
        vision_attempt: VisionAttemptState | None = None,
    ) -> bool:
        """Return whether this specific provider request may have been sent.

        A completed earlier Vision request must not be used as evidence that a
        later text-only repair request was consumed.  Callers therefore pass
        the relevant attempt state explicitly: the Vision path includes its
        parent marker; the repair path relies only on exception metadata.
        """

        return bool(
            (vision_attempt is not None and vision_attempt.vision_started)
            or getattr(error, "vision_started", False)
            or getattr(error, "request_started", False)
            or getattr(error, "ambiguous", False)
        )

    @staticmethod
    def _normalize_consumed_error(error: Exception, *, consumed: bool, request_kind: str) -> None:
        """Make only ambiguous boundary failures terminal/manual.

        Deterministic provider/business codes remain unchanged.  A timeout or
        unavailable process boundary after possible request consumption must
        not reach the worker as the retryable ``AI-PROVIDER-TIMEOUT`` path.
        """

        if not consumed:
            return
        code = str(getattr(error, "code", "") or "")
        preserved_terminal_codes = {"CONFIG_INVALID", "AUTH_REQUIRED", "VLM-004", "VLM-006"}
        boundary_codes = {"AI-PROVIDER-TIMEOUT", "AI-PROVIDER-UNAVAILABLE", "VLM-001"}
        boundary_timeout = isinstance(error, TimeoutError) or code in boundary_codes
        if code in preserved_terminal_codes:
            return
        if not boundary_timeout and not bool(getattr(error, "ambiguous", False)):
            return
        error_metadata: Any = error
        error_metadata.code = "VLM-AMBIGUOUS"
        error_metadata.ambiguous = True
        error_metadata.request_started = True
        if request_kind == "vision":
            error_metadata.vision_started = True

    @staticmethod
    def _failure_metrics(
        provider: VisionProvider,
        *,
        image_path: Path | None = None,
        image_request: bool,
        request_metrics: dict[str, Any] | None = None,
        request_body_bytes: int = 0,
    ) -> dict[str, Any]:
        """Retain parent-known billable evidence when a child is killed."""

        metrics = dict(request_metrics or getattr(provider, "last_request_metrics", {}) or {})
        if image_request:
            try:
                local_image_bytes = image_path.stat().st_size if image_path is not None else 0
            except OSError:
                local_image_bytes = 0
            try:
                reported_image_bytes = max(0, int(metrics.get("image_bytes", 0) or 0))
            except (TypeError, ValueError):
                reported_image_bytes = 0
            metrics["image_bytes"] = max(reported_image_bytes, local_image_bytes)
        else:
            # A provider object can retain the previous Vision metrics after a
            # child-side repair timeout.  Do not label that image as part of
            # the text-only repair request; retain only the parent-known
            # repair context/body size as positive evidence.
            metrics["image_bytes"] = 0
            try:
                reported_body_bytes = max(0, int(metrics.get("request_body_bytes", 0) or 0))
            except (TypeError, ValueError):
                reported_body_bytes = 0
            metrics["request_body_bytes"] = max(reported_body_bytes, max(0, int(request_body_bytes or 0)))
        return metrics

    @staticmethod
    def _requires_unknown_usage(error: Exception) -> bool:
        """Only ambiguous provider outcomes need fail-closed unknown billing."""

        return bool(getattr(error, "ambiguous", False))

    def _record_failed_unknown_request(
        self,
        *,
        provider: VisionProvider,
        model: str,
        job_id: str | None,
        photo_id: str,
        request_type: str,
        started_at: str,
        started_perf: float,
        error: Exception,
        request_kind: str,
        image_path: Path | None = None,
        request_metrics: dict[str, Any] | None = None,
        request_body_bytes: int = 0,
        retry_count: int = 0,
        operation_id: str | None = None,
    ) -> int:
        metrics = self._failure_metrics(
            provider,
            image_path=image_path,
            image_request=request_kind == "vision",
            request_metrics=request_metrics,
            request_body_bytes=request_body_bytes,
        )
        return record_failed_unknown_usage(
            self.usage,
            provider=provider,
            model=model,
            job_id=job_id,
            photo_id=photo_id,
            request_type=request_type,
            started_at=started_at,
            started_perf=started_perf,
            error=error,
            request_metrics=metrics,
            retry_count=retry_count,
            image_bytes=metrics.get("image_bytes", 0),
            error_code=str(getattr(error, "code", "") or "")[:128] or None,
            operation_id=operation_id,
        )

    def _record(
        self,
        provider: VisionProvider | None,
        model: str,
        job_id: str | None,
        photo_id: str,
        request_type: str,
        response: ProviderResponse,
        started_at: str,
        started_perf: float,
        retry_count: int = 0,
        operation_id: str | None = None,
        provider_identity: tuple[str, str] | None = None,
    ) -> tuple[float, int]:
        recorded_model = str(response.served_model or model)
        estimated_cost = provider.estimate_cost(recorded_model, response.usage) if provider is not None else None
        provider_cost = response.usage.provider_reported_cost
        if provider_cost is not None:
            actual_cost = max(0.0, float(provider_cost))
            cost_source = "provider_reported"
        elif estimated_cost is not None:
            actual_cost = None
            cost_source = "estimated"
        else:
            actual_cost = None
            cost_source = "unknown"
        effective_cost = (
            max(0.0, float(provider_cost))
            if provider_cost is not None
            else max(0.0, float(estimated_cost))
            if estimated_cost is not None
            else 0.0
        )
        metrics = dict(response.request_metrics or getattr(provider, "last_request_metrics", {}) or {})
        if provider_identity is None:
            assert provider is not None
            provider_identity = (provider.name, str(getattr(provider, "provider_id", provider.name)))
        usage_id = self.usage.record(
            provider=provider_identity[0],
            provider_id=provider_identity[1],
            model=recorded_model,
            job_id=job_id,
            photo_id=photo_id,
            request_type=request_type,
            input_tokens=response.usage.input_tokens,
            tokens_reported=response.usage.tokens_reported,
            output_tokens=response.usage.output_tokens,
            cached_tokens=response.usage.cached_tokens,
            estimated_cost=estimated_cost,
            actual_cost=actual_cost,
            started_at=started_at,
            latency_ms=int((time.perf_counter() - started_perf) * 1000),
            status="completed",
            retry_count=retry_count,
            request_id=response.request_id,
            reasoning_tokens=response.usage.reasoning_tokens,
            cache_write_tokens=response.usage.cache_write_tokens,
            cost_source=cost_source,
            prompt_chars=metrics.get("prompt_chars", 0),
            schema_chars=metrics.get("schema_chars", 0),
            request_body_bytes=metrics.get("request_body_bytes", 0),
            image_bytes=metrics.get("image_bytes", 0),
            operation_id=operation_id,
        )
        return effective_cost, usage_id

    def _reuse_saved_photo_analysis(
        self, photo, job_id: str | None, provider: VisionProvider | None,
        analysis_context: dict, *, force_recompute: bool,
    ) -> dict | None:
        """Recover the paid result while owning the same lock as transport."""
        sha = str(photo["sha256"] or "")
        photo_id = str(photo["id"])
        if not force_recompute:
            result = self.photos.inherit_existing_analysis(
                photo_id, job_id, analysis_context=analysis_context, include_self=True,
                semantic_only=True, match_plan=False, expected_content_sha256=sha,
            )
            if result is not None:
                if result["schema_version"] in (1, 2, 3):
                    return {"analysis": result, "stage": "history", "_actual_cost": 0}
                result = self._score_result(result, photo)
                result.update(score_kind=SEMANTIC_SCORE_KIND, semantic_scores_available=True)
                return {"analysis": result, "stage": "cache", "_actual_cost": 0}

        operations = BillableOperationRepository(self.photos.database)
        saved = operations.photo_operation(sha, include_completed=not force_recompute, job_id=job_id)
        if saved is None:
            return None
        try:
            context, request, plan, plan_json, response = read_saved_transport(saved)
        except ModelReceiptReadError as exc:
            raise UnreconciledOperationError("無法核對已保存的模型請求，禁止自動重送") from exc
        operation_id = str(saved["id"])
        provider_name = str(context.get("provider") or "stored-provider")
        stored_provider_id = context.get("provider_id") or saved["reserved_provider_id"]
        provider_id = str(stored_provider_id or provider_name)
        model = str(context.get("model") or request.get("model") or response.served_model or "stored-model")
        channels = getattr(provider, "channels", None)
        pricing_provider = next((
            candidate for candidate in ([channel.provider for channel in channels] if channels else [provider])
            if candidate is not None and (
                str(getattr(candidate, "provider_id", candidate.name)) == provider_id
                or (not stored_provider_id and candidate.name == provider_name)
            )
        ), None)
        if pricing_provider is not None and not stored_provider_id:
            provider_id = str(getattr(pricing_provider, "provider_id", pricing_provider.name))
        if saved["state"] in {"started", "approved"}:
            operations.save_response(operation_id, response)
        if saved["state"] != "completed":
            self._record(
                pricing_provider, model, saved["original_job_id"], saved["original_photo_id"] or photo_id,
                "single", response, saved["created_at"], time.perf_counter(),
                operation_id=operation_id, provider_identity=(provider_name, provider_id),
            )
            if self.budgets and (
                response.usage.provider_reported_cost is not None
                or (pricing_provider is not None and response.usage.tokens_reported
                    and pricing_provider.estimate_cost(response.served_model or model, response.usage) is not None)
            ):
                self.budgets.release("vision:" + operation_id)
        result = validate_saved_transport(context, request, plan, plan_json, response).result
        with self.photos.database.transaction(operation="analysis_recover_paid") as connection:
            result = self._save_result(
                photo_id=photo_id, job_id=job_id, stage="single", provider=provider_id, model=model,
                result=result, raw=response.content, photo=photo,
                scoring_version_id=plan.get("scoring_profile_id") or analysis_context.get("scoring_version_id"),
                schema_kind="full", score_kind=SEMANTIC_SCORE_KIND,
                prompt_version=str(context.get("prompt_version") or plan.get("prompt_version") or PROMPT_VERSION),
                analysis_fingerprint=context.get("analysis_fingerprint") or (stored_analysis_fingerprint(plan) if plan else None),
                analysis_spec_json=plan_json,
                vision_request_fingerprint=saved["request_fingerprint"],
                vision_input_spec_json=context.get("vision_input_spec_json"),
                analysis_source="recovered", connection=connection,
            )
            operations.finish(operation_id, connection=connection)
        return {"analysis": result, "stage": "cache", "_actual_cost": 0}

    def _model_call(
        self,
        *,
        provider: VisionProvider,
        image_factory: Callable[[], Any],
        model: str,
        detail: str,
        stage: str,
        job_id: str | None,
        photo_id: str,
        content_sha256: str,
        schema_kind: str,
        reasoning_effort: str = "none",
        caption_controls: dict | None,
        prompt_version: str,
        vision_input: dict,
        analysis_fingerprint: str | None = None,
        provider_prompt_contract_sha256: str | None = None,
        analysis_spec: dict | None = None,
        force_recompute: bool = False,
        manual_request: bool = False,
        _excluded_providers: set[str] | None = None,
        _trace_id: str | None = None,
    ) -> tuple[dict, str, float, bool, str, str, str, str, Usage, int, str | None]:
        plan_model = model
        selected_channel = None
        selected_provider = provider
        # Enumerate Frozen Route identities before consulting network state.
        # A cache hit is valid even while its provider is circuit-open or rate
        # limited, so it must never be hidden by candidate_channels().
        selector = getattr(provider, "route_channels", None)
        if not callable(selector):
            selector = getattr(provider, "candidate_channels", None)
        if callable(selector):
            candidates = selector(excluded=_excluded_providers)
            if not candidates:
                raise ValueError("VLM-005 所有 Provider 暫時不可用或已達 Rate Limit")
            selected_channel = candidates[0]
            selected_provider = selected_channel.provider
            provider_model = str(getattr(selected_channel, "model", "") or "").strip()
            if provider_model:
                # A Provider-specific model is authoritative for both the
                # image request and its text-only repair.  Otherwise a
                # frozen global repair_model could silently send a different
                # (and unsupported) model to the configured Provider.
                model = provider_model
        actual_provider = str(getattr(selected_provider, "provider_id", selected_provider.name))

        fingerprint_material = {
            "content_sha256": content_sha256,
            "actual_provider": actual_provider,
            "model": model,
            "prompt_version": prompt_version,
            "schema_kind": schema_kind,
            "reasoning_effort": reasoning_effort,
            **vision_input,
        }
        if provider_prompt_contract_sha256:
            fingerprint_material["provider_prompt_contract_sha256"] = str(provider_prompt_contract_sha256)
        selected_revision = str(getattr(selected_channel, "analysis_revision", "") or "")
        if selected_revision:
            fingerprint_material["selected_provider_analysis_revision"] = selected_revision
        if analysis_spec is not None:
            schema_version = int(analysis_spec.get("schema_version") or 5)
        else:
            schema_version = 5 if prompt_version.startswith("photo-analysis-v5-") else SCHEMA_VERSION
        if schema_version not in {5, SCHEMA_VERSION}:
            raise ValueError("分析計畫的 Schema 版本不支援")
        request_fingerprint = fingerprint({**fingerprint_material, "schema_version": schema_version})
        if not provider_prompt_contract_sha256 and analysis_spec is not None:
            legacy_controls = {
                "scoring_rules": analysis_spec.get("scoring_rules_sha256") or analysis_spec.get("scoring_rules"),
                "caption_controls": caption_controls or analysis_spec.get("caption_controls"),
                "provider_revision": analysis_spec.get("provider_behavior_revision"),
            }
            if any(legacy_controls.values()):
                # Never strand an already paid response on its original key.
                original_key = request_fingerprint
                if not force_recompute and (
                    self.photos.get_ai_cache(
                        content_sha256=content_sha256, provider=actual_provider, model_name=model,
                        prompt_version=prompt_version, schema_version=schema_version,
                        schema_kind=schema_kind, vision_request_fingerprint=original_key,
                    ) is not None or BillableOperationRepository(self.photos.database).check_retry(
                        content_sha256, original_key, reuse_completed=True, job_id=job_id,
                    )
                ):
                    raise SavedModelResultAvailableError("舊版分析有付費紀錄，先復原原始回覆")
                request_fingerprint = fingerprint({
                    **fingerprint_material, "schema_version": schema_version,
                    "legacy_controls": legacy_controls,
                })
        cache_schema_kind = schema_kind
        cache_schema_version = schema_version
        vision_json = canonical_json(vision_input)

        def get_cache() -> dict | None:
            cached = self.photos.get_ai_cache(
                content_sha256=content_sha256, provider=actual_provider, model_name=model,
                prompt_version=prompt_version, schema_version=schema_version,
                schema_kind=cache_schema_kind, vision_request_fingerprint=request_fingerprint,
            )
            if cached is None and analysis_spec is not None and not force_recompute:
                cached = self.photos.equivalent_provider_result(content_sha256, actual_provider, model, analysis_spec)
            if cached is not None:
                try:
                    validate_analysis_result(cached["result"])
                except (AnalysisValidationError, KeyError, TypeError, ValueError):
                    return None
            return cached

        baseline_cache_created_at: str | None = None
        if force_recompute:
            baseline = get_cache()
            if baseline is not None:
                baseline_cache_created_at = str(baseline["created_at"])
        if not force_recompute:
            cached = get_cache()
            if cached is not None:
                try:
                    self._activity(
                        "DEBUG",
                        "caption_cache_hit",
                        "Caption AI Cache 命中",
                        job_id=job_id,
                        photo_id=photo_id,
                        stage=stage,
                        trace_id=_trace_id or request_fingerprint,
                    )
                    return (
                        validate_analysis_result(cached["result"]),
                        str(cached["raw_json"]),
                        0.0,
                        True,
                        actual_provider,
                        model,
                        request_fingerprint,
                        vision_json,
                        Usage(),
                        0,
                        _trace_id,
                    )
                except AnalysisValidationError:
                    pass

        def is_force_generation(cache_row: dict) -> bool:
            return (
                not force_recompute
                or baseline_cache_created_at is None
                or str(cache_row["created_at"]) != baseline_cache_created_at
            )

        cache_key = request_fingerprint
        self._activity(
            "DEBUG",
            "caption_cache_miss",
            "Caption AI Cache 未命中",
            job_id=job_id,
            photo_id=photo_id,
            stage=stage,
            trace_id=_trace_id or prompt_version,
        )
        has_checkpoint = BillableOperationRepository(self.photos.database).check_retry(
            content_sha256, request_fingerprint, reuse_completed=not force_recompute, job_id=job_id,
        )
        owner_id = str(uuid4())
        provider_timeout = max(5, int(getattr(selected_provider, "timeout", 120)))
        # A legal owner may need one vision call and one JSON repair.  Wait no
        # less than that bounded lease, so a healthy owner is never displaced.
        reservation_lease_seconds = provider_timeout * 2 + max(10, provider_timeout // 10)
        deadline = time.monotonic() + reservation_lease_seconds
        waited_for_owner = False
        while not self.photos.acquire_ai_cache_reservation(
            cache_key, owner_id, lease_seconds=reservation_lease_seconds
        ):
            waited_for_owner = True
            if time.monotonic() >= deadline:
                raise TimeoutError("AI-CACHE-001 等待相同分析結果逾時")
            time.sleep(0.05)
            # A forced request ignores a pre-existing entry, but once another
            # forced owner has completed its fresh result, all waiters share it.
            cached = get_cache()
            if cached is not None and is_force_generation(cached):
                self._activity(
                    "DEBUG",
                    "caption_cache_hit",
                    "等待中的 Caption AI Cache 已完成",
                    job_id=job_id,
                    photo_id=photo_id,
                    stage=stage,
                    trace_id=_trace_id or prompt_version,
                )
                return (
                    validate_analysis_result(cached["result"]),
                    str(cached["raw_json"]),
                    0.0,
                    True,
                    actual_provider,
                    model,
                    request_fingerprint,
                    vision_json,
                    Usage(),
                    0,
                    _trace_id,
                )
        if not force_recompute or waited_for_owner:
            cached = get_cache()
            if cached is not None and is_force_generation(cached):
                self.photos.finish_ai_cache_reservation(cache_key, owner_id)
                if _trace_id:
                    self._activity("INFO", "caption_cache_hit", "備援改用已保存的模型結果",
                                   trace_id=_trace_id, photo_id=photo_id, job_id=job_id, stage=stage)
                return (
                    validate_analysis_result(cached["result"]),
                    str(cached["raw_json"]),
                    0.0,
                    True,
                    actual_provider,
                    model,
                    request_fingerprint,
                    vision_json,
                    Usage(),
                    0,
                    _trace_id,
                )
        trace_id = _trace_id
        # Budget/cache/trace checks can fail before a request is started.  Keep
        # the attempt state available to the exception path in every case.
        vision_attempt = VisionAttemptState()
        try:
            # A rejected budget has not entered the model-call lifecycle and
            # therefore must not create an empty observational Trace.
            if trace_id is None and self.budgets and not has_checkpoint:
                self.budgets.assert_request_allowed(job_id, photo_id)
            trace_id = trace_id or self._trace_write(
                "start_run",
                job_id=job_id,
                photo_id=photo_id,
                stage=stage,
                prompt_version=prompt_version,
                analysis_fingerprint=analysis_fingerprint,
                vision_request_fingerprint=request_fingerprint,
            )
            # The only owner generates a JPEG, after both cache checks.
            with image_factory() as image:
                result, raw, cost, usage, latency, checkpoint_reused = self._perform_uncached_model_call(
                    cache_reader=get_cache, fresh_generation=is_force_generation,
                    reservation=(cache_key, owner_id, reservation_lease_seconds),
                    provider=provider,
                    selected_channel=selected_channel,
                    image=image,
                    model=model,
                    detail=detail,
                    stage=stage,
                    job_id=job_id,
                    photo_id=photo_id,
                    content_sha256=content_sha256,
                    schema_kind=schema_kind,
                    reasoning_effort=reasoning_effort,
                    caption_controls=caption_controls,
                    prompt_version=prompt_version,
                    cache_schema_kind=cache_schema_kind,
                    cache_schema_version=cache_schema_version,
                    vision_request_fingerprint=request_fingerprint,
                    vision_input_spec_json=vision_json,
                    cache_provider_identity=actual_provider,
                    vision_attempt=vision_attempt,
                    provider_request_context_id=(
                        f"{stage}|{job_id or 'manual'}|{photo_id}|{request_fingerprint}|"
                        f"{hashlib.sha256(owner_id.encode('utf-8')).hexdigest()[:16]}"
                    ),
                    trace_id=trace_id,
                    reuse_completed=not force_recompute,
                    operation_context={
                        "manual_request": manual_request,
                        "analysis_fingerprint": analysis_fingerprint,
                        "analysis_spec_json": canonical_json(analysis_spec) if analysis_spec is not None else None,
                    },
                )
        except CacheReservationLost as exc:
            self._trace_write("complete_run", trace_id, status="FAILED", error_message=str(exc))
            raise
        except Exception as exc:
            self.photos.finish_ai_cache_reservation(cache_key, owner_id, error=str(exc))
            if getattr(exc, "code", None) == SavedModelResultAvailableError.code and request_definitely_not_sent(exc):
                self._trace_write("complete_run", trace_id, status="SUCCESS", error_message=str(exc))
                # Isolated transports return the child's error code, not its Python type.
                raise SavedModelResultAvailableError(str(exc)) from exc
            record_outcome = getattr(self.photos, "record_analysis_request_outcome", None)
            if callable(record_outcome):
                ambiguous = bool(getattr(exc, "ambiguous", False))
                try:
                    record_outcome(
                        photo_id=photo_id,
                        job_id=job_id,
                        provider=actual_provider,
                        model=model,
                        request_fingerprint=request_fingerprint,
                        outcome="ambiguous_failed" if ambiguous else "failed",
                        error_code=getattr(exc, "code", None),
                        error_message=str(exc),
                        requires_manual_confirmation=ambiguous,
                    )
                except Exception as persist_error:
                    # The original provider failure remains authoritative; a
                    # telemetry write must never cause a second image call.
                    self._activity(
                        "ERROR",
                        "analysis_outcome_persist_failed",
                        "AI 請求結果無法持久化",
                        job_id=job_id,
                        photo_id=photo_id,
                        error=str(persist_error)[:500],
                    )
            # A timeout/connection failure after a vision POST may have
            # completed remotely.  Keep the reservation error visible and
            # never send the same image to another Provider automatically.
            if vision_attempt.vision_started or bool(getattr(exc, "vision_started", False)) or bool(
                getattr(exc, "ambiguous", False)
            ):
                self._trace_write(
                    "complete_run",
                    trace_id,
                    status=(
                        "AMBIGUOUS"
                        if bool(getattr(exc, "ambiguous", False))
                        else "TIMEOUT"
                        if isinstance(exc, TimeoutError)
                        else "FAILED"
                    ),
                    error_code=str(getattr(exc, "code", "") or "") or None,
                    error_message=str(exc),
                )
                raise
            channels = getattr(provider, "channels", ())
            excluded = set(_excluded_providers or ()) | {actual_provider}
            if selected_channel is not None and len(excluded) < len(channels):
                return self._model_call(
                    provider=provider,
                    image_factory=image_factory,
                    model=plan_model,
                    detail=detail,
                    stage=stage,
                    job_id=job_id,
                    photo_id=photo_id,
                    content_sha256=content_sha256,
                    schema_kind=schema_kind,
                    reasoning_effort=reasoning_effort,
                    caption_controls=caption_controls,
                    prompt_version=prompt_version,
                    analysis_fingerprint=analysis_fingerprint,
                    vision_input=vision_input,
                    provider_prompt_contract_sha256=provider_prompt_contract_sha256,
                    analysis_spec=analysis_spec,
                    force_recompute=force_recompute,
                    manual_request=manual_request,
                    _excluded_providers=excluded,
                    _trace_id=trace_id,
                )
            self._trace_write(
                "complete_run",
                trace_id,
                status=(
                    "AMBIGUOUS"
                    if bool(getattr(exc, "ambiguous", False))
                    else "TIMEOUT"
                    if isinstance(exc, TimeoutError)
                    else "FAILED"
                ),
                error_code=str(getattr(exc, "code", "") or "") or None,
                error_message=str(exc),
            )
            raise
        self.photos.finish_ai_cache_reservation(cache_key, owner_id)
        return (
            result,
            raw,
            cost,
            checkpoint_reused,
            actual_provider,
            model,
            request_fingerprint,
            vision_json,
            usage,
            latency,
            trace_id,
        )

    def _perform_uncached_model_call(self, *, cache_reader=None, fresh_generation=None, reservation=None, **kwargs):
        with self.photos.database.operation_lock(paid_operation_lock_name(kwargs["content_sha256"])):
            # A previous owner can finish while this caller waits for the paid lock.
            # Recheck here even on force, using the generation seen before waiting.
            if cache_reader is not None and fresh_generation is not None:
                latest = cache_reader()
                if latest is not None and fresh_generation(latest):
                    return validate_analysis_result(latest["result"]), str(latest["raw_json"]), 0.0, Usage(), 0, True
            if reservation is not None and not self.photos.renew_ai_cache_reservation(*reservation):
                raise CacheReservationLost("AI-CACHE-001 其他工作已接手，未再次送出照片")
            return self._perform_uncached_model_call_locked(**kwargs)

    def _perform_uncached_model_call_locked(
        self,
        *,
        provider: VisionProvider,
        selected_channel=None,
        image: Path,
        model: str,
        detail: str,
        stage: str,
        job_id: str | None,
        photo_id: str,
        content_sha256: str,
        schema_kind: str,
        reasoning_effort: str,
        caption_controls: dict | None,
        prompt_version: str,
        cache_schema_kind: str,
        cache_schema_version: int | None,
        vision_request_fingerprint: str,
        vision_input_spec_json: str,
        cache_provider_identity: str,
        vision_attempt: VisionAttemptState,
        provider_request_context_id: str,
        trace_id: str | None,
        reuse_completed: bool = True,
        operation_context: dict | None = None,
    ) -> tuple[dict, str, float, Usage, int, bool]:
        started_at = datetime.now(timezone.utc).isoformat()
        started_perf = time.perf_counter()
        settings = self.budgets.settings if self.budgets else self.settings
        max_tokens = analysis_output_token_cap(settings)
        actual_call_provider = selected_channel.provider if selected_channel is not None else provider
        vision_attempt_id = self._trace_write(
            "start_attempt",
            trace_id,
            attempt_kind="vision",
            provider=actual_call_provider.name,
            provider_id=str(getattr(actual_call_provider, "provider_id", actual_call_provider.name)),
            requested_model=model,
        )
        try:
            operations = BillableOperationRepository(self.photos.database)
            operation_id, checkpoint = operations.begin(
                content_sha256, vision_request_fingerprint, reuse_completed=reuse_completed, guard_paid_photo=True,
                context={
                    **(operation_context or {}),
                    "provider": actual_call_provider.name, "provider_id": getattr(actual_call_provider, "provider_id", actual_call_provider.name),
                    "model": model, "photo_id": photo_id, "job_id": job_id, "prompt_version": prompt_version,
                    "schema_version": cache_schema_version, "caption_controls": caption_controls,
                    "vision_input_spec_json": vision_input_spec_json,
                },
            )
            completed_checkpoint = checkpoint is not None and operations.is_completed(operation_id)
            if checkpoint is None and self.budgets:
                try:
                    self.budgets.reserve(
                        "vision:" + operation_id,
                        self.budgets.estimate_reserve(actual_call_provider, model, output_tokens=max_tokens),
                        job_id=job_id, photo_id=photo_id, provider_id=getattr(actual_call_provider, "provider_id", None),
                    )
                except Exception:
                    operations.finish(operation_id, not_sent=True)
                    raise
        except Exception as exc:
            self._trace_write("update_attempt_from_call", vision_attempt_id, None, status="FAILED",
                              error_code="AI-NOT-SENT", error_message=type(exc).__name__,
                              completed_at=datetime.now(timezone.utc).isoformat())
            raise
        try:
            call: dict[str, Any] = {
                "image_path": image,
                "model": model,
                "detail": detail,
                "stage": stage,
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
                "caption_controls": caption_controls,
                "provider_request_context_id": provider_request_context_id,
            }
            if getattr(actual_call_provider, "supports_prompt_version", False):
                call["prompt_version"] = prompt_version
            if getattr(actual_call_provider, "supports_photo_context", False):
                photo_context = json.loads(vision_input_spec_json).get("photo_context")
                if photo_context:
                    call["photo_context"] = photo_context
            if self.process_boundary is None:
                # Cooperative providers may use this mutable marker to tell
                # the caller exactly when their transport has been handed the
                # image.  It is deliberately not sent into a child process.
                call["vision_attempt"] = vision_attempt
            if checkpoint is not None:
                response = checkpoint
            else:
                from inktime.app.core.model_upload_guard import assert_upload_allowed
                from inktime.app.repositories.model_evidence import save_model_request
                if not getattr(actual_call_provider, "archives_model_evidence", False):
                    save_model_request(self.photos.database, operation_id, {
                        "image_path": Path(image), "model": model, "detail": detail, "stage": stage,
                        "max_tokens": max_tokens, "reasoning_effort": reasoning_effort,
                        "caption_controls": caption_controls, "prompt_version": prompt_version,
                        "content_sha256": content_sha256,
                        "vision_request_fingerprint": vision_request_fingerprint,
                    })
                guard = {"database_path": str(self.photos.database.path), "photo_id": photo_id,
                         "job_id": job_id, "operation_id": operation_id,
                         "expected_content_sha256": content_sha256, "reuse_completed": reuse_completed}
                assert_upload_allowed(**guard)
                if getattr(actual_call_provider, "supports_upload_guard", False):
                    call["upload_guard"] = guard
                if selected_channel is not None and hasattr(provider, "_execute_sticky"):
                    response = provider._execute_sticky(
                        selected_channel,
                        "analyze",
                        boundary=self.process_boundary,
                        **call,
                    )
                elif self.process_boundary is not None and hasattr(provider, "analyze_isolated"):
                    response = provider.analyze_isolated(self.process_boundary, **call)
                elif self.process_boundary is not None:
                    specification = provider.process_spec()
                    if specification is None:
                        self.process_boundary.record_cooperative()
                        response = provider.analyze(**call, vision_attempt=vision_attempt)
                    else:
                        response = self.process_boundary.call_provider(
                            specification,
                            "analyze",
                            timeout_seconds=provider_process_timeout(provider),
                            kwargs=call,
                        )
                else:
                    response = provider.analyze(**call)
            vision_attempt.vision_started = True
            vision_attempt.vision_completed = True
            if checkpoint is None:
                operations.save_response(operation_id, response)
        except TimeoutError as timeout_error:
            if request_definitely_not_sent(timeout_error) and not vision_attempt.vision_started:
                operations.finish(operation_id, not_sent=True)
                if self.budgets:
                    self.budgets.release("vision:" + operation_id)
            self._trace_write(
                "update_attempt_from_call",
                vision_attempt_id,
                getattr(timeout_error, "call_trace", None),
                status="AMBIGUOUS" if bool(getattr(timeout_error, "ambiguous", False)) else "TIMEOUT",
                error_code=str(getattr(timeout_error, "code", "") or "AI-PROVIDER-TIMEOUT"),
                error_message=str(timeout_error),
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            consumed = self._request_was_consumed(timeout_error, vision_attempt=vision_attempt)
            unknown_usage_id = None
            if consumed:
                self._normalize_consumed_error(timeout_error, consumed=True, request_kind="vision")
                if self._requires_unknown_usage(timeout_error):
                    try:
                        unknown_usage_id = self._record_failed_unknown_request(
                            provider=selected_channel.provider if selected_channel is not None else provider,
                            model=model,
                            job_id=job_id,
                            photo_id=photo_id,
                            request_type=stage,
                            started_at=started_at,
                            started_perf=started_perf,
                            error=timeout_error,
                            request_kind="vision",
                            operation_id=operation_id,
                            image_path=image,
                            request_metrics=getattr(
                                selected_channel.provider if selected_channel is not None else provider,
                                "last_request_metrics",
                                {},
                            ),
                        )
                    except Exception as usage_error:
                        self._activity(
                            "ERROR",
                            "provider_failed_usage_persist_failed",
                            "Provider 未知成本記錄失敗",
                            job_id=job_id,
                            photo_id=photo_id,
                            error=str(usage_error)[:500],
                        )
            if unknown_usage_id is not None:
                self._trace_write(
                    "update_attempt_from_call",
                    vision_attempt_id,
                    getattr(timeout_error, "call_trace", None),
                    api_usage_id=unknown_usage_id,
                )
            self._activity(
                "WARNING",
                "provider_timeout",
                "Caption Provider 請求逾時",
                job_id=job_id,
                photo_id=photo_id,
                stage=stage,
                error_code=str(getattr(timeout_error, "code", "") or "AI-PROVIDER-TIMEOUT"),
            )
            raise
        except Exception as error:
            if (openai_request_rejected(actual_call_provider, error) or compatible_rejection_confirmed(actual_call_provider, error)):
                operations.finish_rejected(operation_id, error)
                if self.budgets:
                    self.budgets.release("vision:" + operation_id)
            if request_definitely_not_sent(error) and not vision_attempt.vision_started:
                operations.finish(operation_id, not_sent=True)
                if self.budgets:
                    self.budgets.release("vision:" + operation_id)
            self._trace_write(
                "update_attempt_from_call",
                vision_attempt_id,
                getattr(error, "call_trace", None),
                status="AMBIGUOUS" if bool(getattr(error, "ambiguous", False)) else "FAILED",
                error_code=str(getattr(error, "code", "") or "AI-PROVIDER-UNAVAILABLE"),
                error_message=str(error),
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            consumed = self._request_was_consumed(error, vision_attempt=vision_attempt)
            unknown_usage_id = None
            if consumed:
                self._normalize_consumed_error(error, consumed=True, request_kind="vision")
                if self._requires_unknown_usage(error):
                    try:
                        unknown_usage_id = self._record_failed_unknown_request(
                            provider=selected_channel.provider if selected_channel is not None else provider,
                            model=model,
                            job_id=job_id,
                            photo_id=photo_id,
                            request_type=stage,
                            started_at=started_at,
                            started_perf=started_perf,
                            error=error,
                            request_kind="vision",
                            operation_id=operation_id,
                            image_path=image,
                            request_metrics=getattr(
                                selected_channel.provider if selected_channel is not None else provider,
                                "last_request_metrics",
                                {},
                            ),
                        )
                    except Exception as usage_error:
                        self._activity(
                            "ERROR",
                            "provider_failed_usage_persist_failed",
                            "Provider 未知成本記錄失敗",
                            job_id=job_id,
                            photo_id=photo_id,
                            error=str(usage_error)[:500],
                        )
            if unknown_usage_id is not None:
                self._trace_write(
                    "update_attempt_from_call",
                    vision_attempt_id,
                    getattr(error, "call_trace", None),
                    api_usage_id=unknown_usage_id,
                )
            self._activity(
                "ERROR",
                "provider_request_failed",
                "Caption Provider 請求失敗",
                job_id=job_id,
                photo_id=photo_id,
                stage=stage,
                error_code="AI-PROVIDER-UNAVAILABLE",
            )
            raise
        vision_usage_id = None
        try:
            total_cost, vision_usage_id = self._record(
                actual_call_provider, model, job_id, photo_id, stage, response, started_at, started_perf,
                operation_id=operation_id,
            )
            if self.budgets and (response.usage.provider_reported_cost is not None or
                                 (response.usage.tokens_reported and actual_call_provider.estimate_cost(str(response.served_model or model), response.usage) is not None)):
                self.budgets.release("vision:" + operation_id)
            self._trace_write(
                "update_run_progress",
                trace_id,
                response_received_at=(
                    response.call_trace.response_received_at if response.call_trace is not None else None
                ),
            )
            total_input_tokens = response.usage.input_tokens
            total_output_tokens = response.usage.output_tokens
            total_cached_tokens = response.usage.cached_tokens
            total_reasoning_tokens = response.usage.reasoning_tokens
            parse_started_at = datetime.now(timezone.utc).isoformat()
            assert_complete_response(response)
        except Exception as exc:
            self._trace_write("update_attempt_from_call", vision_attempt_id, response.call_trace,
                              status="FAILED", error_code="AI-RESPONSE-INCOMPLETE" if response.refusal or
                              response.finish_reason in {"length", "content_filter", "max_tokens"} else "AI-RECEIPT",
                              error_message=type(exc).__name__, api_usage_id=vision_usage_id,
                              served_model=response.served_model, completed_at=datetime.now(timezone.utc).isoformat())
            raise
        try:
            local_json = extract_json_value(response.content)
            candidate = local_json if isinstance(local_json, dict) else response.content
            result = validate_model_response(
                candidate, caption_controls=caption_controls,
                schema_version=int(cache_schema_version or SCHEMA_VERSION),
            )
            raw = response.content
            parsed_at = datetime.now(timezone.utc).isoformat()
            self._trace_write(
                "update_attempt_from_call",
                vision_attempt_id,
                response.call_trace,
                status="SUCCESS",
                served_model=response.served_model,
                api_usage_id=vision_usage_id,
                response_parsed=candidate,
                parse_started_at=parse_started_at,
                parsed_at=parsed_at,
                completed_at=parsed_at,
            )
        except Exception as validation_error:
            self._trace_write(
                "update_attempt_from_call",
                vision_attempt_id,
                response.call_trace,
                status="VALIDATION_FAILED",
                served_model=response.served_model,
                api_usage_id=vision_usage_id,
                response_parsed=locals().get("candidate"),
                parse_started_at=parse_started_at,
                parsed_at=datetime.now(timezone.utc).isoformat(),
                error_code="ANALYSIS-SCHEMA-INVALID",
                error_message=str(validation_error),
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            raise
        with self.photos.database.transaction(operation="analysis_cache_checkpoint") as connection:
            self.photos.put_ai_cache(
                content_sha256=content_sha256,
                provider=cache_provider_identity,
                model_name=model,
                prompt_version=prompt_version,
                # The frozen plan owns the cache identity; accepted legacy
                # payloads retain their original schema for compatibility.
                # Legacy plans retain the result's historical schema version.
                schema_version=int(cache_schema_version or result["schema_version"]),
                schema_kind=cache_schema_kind,
                result=result,
                raw_json=raw,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cached_tokens=total_cached_tokens,
                estimated_cost=total_cost,
                latency_ms=int((time.perf_counter() - started_perf) * 1000),
                vision_request_fingerprint=vision_request_fingerprint,
                vision_input_spec_json=vision_input_spec_json,
                connection=connection,
            )
            operations.finish(operation_id, connection=connection)
        latency = int((time.perf_counter() - started_perf) * 1000)
        return (
            result,
            raw,
            0.0 if completed_checkpoint else total_cost,
            Usage() if completed_checkpoint else Usage(
                total_input_tokens,
                total_output_tokens,
                total_cached_tokens,
                total_reasoning_tokens,
            ),
            latency,
            completed_checkpoint,
        )

    def analyze_photo(
        self,
        *,
        photo_id: str,
        job_id: str | None,
        provider: VisionProvider | None,
        strategy: str,
        provider_error: ProviderUnavailableError | None = None,
        low_model: str = "low-cost-vision",
        high_model: str = "high-quality-vision",
        stage_two_threshold: float = 65,
        scoring_version_id: str | None = None,
        force_ai: bool = False,
        force_actor: str = "system",
        force_recompute: bool = False,
        analysis_plan: dict | None = None,
        expected_content_sha256: str | None = None,
        saved_result_only: bool = False,
    ) -> dict:
        photo = self.photos.get_with_path(photo_id)
        if photo is None:
            raise FileNotFoundError("SCAN-001 找不到照片資料")
        if expected_content_sha256 is not None and photo["sha256"] != expected_content_sha256:
            raise JobConfigurationError("照片內容已變更。請重新選取照片建立工作。")
        source = safe_join(Path(photo["root_path"]), str(photo["relative_path"]), decode_url=False)
        if not source.is_file():
            raise FileNotFoundError("SCAN-001 找不到照片檔案")
        source_verification = assert_source_content(source, photo["sha256"])
        if self.location_enrichment is not None:
            self.location_enrichment.enrich(photo)
        photo = self._ensure_e6_suitability(photo_id, photo, source)
        analysis_spec = dict(analysis_plan or {})
        if not analysis_spec:
            analysis_spec = build_analysis_plan(
                strategy=strategy,
                provider_route=[],
                low_model=low_model,
                high_model=high_model,
                stage_two_threshold=stage_two_threshold,
                scoring_profile_id=scoring_version_id or "",
                caption_controls=self._caption_controls(),
                prompt_version=self._prompt_version(self._caption_controls()),
                high_image_max_side=int(
                    self.settings.get(
                        "analysis.image_max_side", self.settings.get("analysis.high_image_max_side", 1024)
                    )
                )
                if self.settings
                else 1024,
                repair_policy={"enabled": False},
            )
        analysis_spec = normalize_analysis_plan(analysis_spec)
        analysis_spec["reasoning_effort"] = normalize_reasoning_effort(
            analysis_spec.get("reasoning_effort", "none")
        )
        strategy = str(analysis_spec["strategy"])
        model = str(analysis_spec.get("model") or analysis_spec.get("high_model") or "")
        caption_controls = dict(analysis_spec.get("caption_controls") or {}) or None
        prompt_version = str(analysis_spec["prompt_version"])
        plan_schema_version = int(analysis_spec["schema_version"])
        vision_input = dict(analysis_spec["vision_input"])
        image_max_side = int(vision_input["max_side"])
        scoring_version_id = str(analysis_spec["scoring_profile_id"]) or scoring_version_id
        analysis_spec_json = canonical_json(analysis_spec)
        analysis_fingerprint = stored_analysis_fingerprint(analysis_spec)
        content_sha = str(photo["sha256"] or "")
        plan_prefilter = {
            "analysis.prefilter_enabled": bool(analysis_spec.get("prefilter", {}).get("enabled", True)),
            "analysis.prefilter_screenshots": bool(
                analysis_spec.get("prefilter", {}).get("screenshots_enabled", True)
            ),
            "analysis.prefilter_low_quality": bool(
                analysis_spec.get("prefilter", {}).get("low_quality_enabled", True)
            ),
            "analysis.prefilter_sensitivity": str(
                analysis_spec.get("prefilter", {}).get("sensitivity", "conservative")
            ),
            "analysis.e6_prefilter_enabled": bool(analysis_spec.get("prefilter", {}).get("e6_enabled", True)),
            "analysis.e6_min_score": float(analysis_spec.get("prefilter", {}).get("e6_min_score", 25)),
        }
        execution_policy = dict(analysis_spec.get("ai_execution_policy") or {})
        if str(execution_policy.get("execution_mode", "automatic_ai")) == "disabled":
            raise AnalysisDisabledError("目前分析執行模式為完全停用，不會建立新的分析結果")

        def local_context(schema_kind: str) -> dict[str, Any]:
            input_spec = {
                "mode": "local-only",
                "schema_kind": schema_kind,
                "feature_version": FEATURE_VERSION,
                "analysis_plan_fingerprint": analysis_fingerprint,
            }
            input_json = canonical_json(input_spec)
            return {
                "prompt_version": prompt_version,
                "analysis_fingerprint": analysis_fingerprint,
                "analysis_spec_json": analysis_spec_json,
                "vision_request_fingerprint": fingerprint(
                    {
                        "content_sha256": content_sha,
                        "provider_id": "local",
                        "prompt_version": prompt_version,
                        **input_spec,
                    }
                ),
                "vision_input_spec_json": input_json,
            }

        self._activity(
            "DEBUG",
            "photo_analysis_started",
            "照片分析開始",
            job_id=job_id,
            photo_id=photo_id,
            stage=strategy,
            trace_id=prompt_version,
        )
        # Reuse identical bytes and semantic inputs across local ranking/version
        # changes, while retaining the current full plan for result provenance.
        analysis_context = {
            "analysis_fingerprint": analysis_fingerprint,
            "analysis_spec_json": analysis_spec_json,
            "scoring_version_id": scoring_version_id,
        }
        inherited = None
        if not force_recompute and (strategy == "local" or photo["latest_score_kind"] != SEMANTIC_SCORE_KIND):
            inherited = self.photos.inherit_existing_analysis(
                photo_id, job_id, analysis_context=analysis_context, expected_content_sha256=content_sha,
            )
        if inherited is not None:
            return {"analysis": inherited, "stage": "inherited", "_actual_cost": 0}
        if strategy == "local":
            result = validate_analysis_result(self._local_result(photo, schema_version=plan_schema_version))
            raw = json.dumps(result, ensure_ascii=False)
            result = self._save_result(
                photo_id=photo_id,
                job_id=job_id,
                stage="local",
                provider="local",
                model="local",
                result=result,
                raw=raw,
                photo=photo,
                scoring_version_id=scoring_version_id,
                schema_kind="basic",
                score_kind=LOCAL_QUALITY_SCORE_KIND,
                **local_context("basic"),
            )
            return {"analysis": result, "stage": "local", "_actual_cost": 0}

        content_candidate = content_only_exclusion(photo)
        if not content_candidate and (not bool(photo["eligible"]) or str(photo["exclusion_status"] or "") in {
            "auto_excluded", "manually_excluded"
        }):
            result = validate_analysis_result(
                self._prefilter_result(
                    photo, policy_settings=plan_prefilter, schema_version=plan_schema_version,
                )
                or self._local_result(photo, schema_version=plan_schema_version)
            )
            raw = json.dumps(result, ensure_ascii=False)
            result = self._save_result(
                photo_id=photo_id,
                job_id=job_id,
                stage="prefilter",
                provider="local",
                model=FEATURE_VERSION,
                result=result,
                raw=raw,
                photo=photo,
                scoring_version_id=scoring_version_id,
                schema_kind="basic",
                score_kind=LOCAL_QUALITY_SCORE_KIND,
                **local_context("basic"),
            )
            return {"analysis": result, "stage": "prefilter", "_actual_cost": 0}

        # A cache hit or saved receipt does not require a usable provider, a
        # thumbnail, or new budget. Busy owners are handled by the model fence.
        operation_lock_name = paid_operation_lock_name(content_sha)
        operation_lock = (
            self.photos.database.operation_lock(operation_lock_name) if saved_result_only else
            self.photos.database.try_acquire_operation_lock(operation_lock_name)
        )
        if operation_lock is not None:
            with operation_lock:
                saved_result = self._reuse_saved_photo_analysis(
                    photo, job_id, provider, analysis_context, force_recompute=force_recompute,
                )
            if saved_result is not None:
                return saved_result

        if saved_result_only:
            raise UnreconciledOperationError("找不到可用的已保存模型結果；此工作只可恢復原回應")
        if provider_error is not None:
            raise provider_error

        prefilter_evaluation = self.prefilter_snapshot(photo, policy_settings=plan_prefilter)
        classify_content = content_candidate or prefilter_evaluation["primary_reason"] == "screenshot"
        if (not force_ai and self.settings is not None and prefilter_evaluation["excluded"]
                and not (classify_content and self._allow_ai_for_photo(
                    photo_id, force_ai=False, execution_policy=execution_policy, job_id=job_id,
                ))):
            result = validate_analysis_result(self._local_result(photo, schema_version=plan_schema_version))
            raw = json.dumps(result, ensure_ascii=False)
            result = self._save_result(
                photo_id=photo_id,
                job_id=job_id,
                stage="prefilter",
                provider="local",
                model="local-prefilter",
                result=result,
                raw=raw,
                photo=photo,
                scoring_version_id=scoring_version_id,
                schema_kind="basic",
                score_kind=LOCAL_QUALITY_SCORE_KIND,
                **local_context("basic"),
                prefilter_evaluation=prefilter_evaluation,
            )
            return {"analysis": result, "stage": "prefilter", "_actual_cost": 0}

        if not self._allow_ai_for_photo(photo_id, force_ai=force_ai, execution_policy=execution_policy, job_id=job_id) or (
            not force_ai and self._photo_limits_reached(execution_policy)
        ):
            result = validate_analysis_result(self._local_result(photo, schema_version=plan_schema_version))
            raw = json.dumps(result, ensure_ascii=False)
            result = self._save_result(
                photo_id=photo_id,
                job_id=job_id,
                stage="local_fallback",
                provider="local",
                model="local-quality-v3",
                result=result,
                raw=raw,
                photo=photo,
                scoring_version_id=scoring_version_id,
                schema_kind="basic",
                score_kind=LOCAL_QUALITY_SCORE_KIND,
                **local_context("basic"),
            )
            return {"analysis": result, "stage": "local_fallback", "_actual_cost": 0}
        if provider is None:
            raise ProviderUnavailableError("VLM-008 尚未設定可用 Provider")

        sha = str(photo["sha256"] or "")
        if not sha or str(photo["local_features_status"] or "") != "complete":
            raise ValueError("IMG-003 照片尚未完成本地預處理")
        if observation_caption_enabled(prompt_version):
            photo_context = self.photos.get_caption_context(photo_id, sha)
            if photo_context:
                vision_input["photo_context"] = photo_context
        total_cost = 0.0

        def record_force(provider_name: str, model_name: str) -> None:
            if force_ai:
                self.photos.record_force_ai_event(
                    photo_id,
                    job_id=job_id,
                    provider=provider_name,
                    provider_name=str(getattr(provider, "name", provider_name)),
                    model=model_name,
                    actor=force_actor,
                )

        try:
            (
                result, raw, cost, cache_hit, actual_provider, actual_model, request_fingerprint,
                input_spec_json, _usage, _latency, ai_trace_id,
            ) = self._model_call(
                manual_request=force_ai,
                provider=provider,
                image_factory=lambda: self.thumbnails.acquire_for_use(
                    source, sha, image_max_side, verify_source=True, source_verification=source_verification,
                ),
                model=model,
                detail=str(vision_input.get("detail", "high")),
                stage="single",
                job_id=job_id,
                photo_id=photo_id,
                content_sha256=sha,
                schema_kind="full",
                reasoning_effort=str(analysis_spec["reasoning_effort"]),
                caption_controls=caption_controls,
                prompt_version=prompt_version,
                analysis_fingerprint=analysis_fingerprint,
                vision_input=vision_input,
                provider_prompt_contract_sha256=str(analysis_spec.get("provider_prompt_contract_sha256") or "") or None,
                analysis_spec=analysis_spec,
                force_recompute=force_recompute,
            )
        except (SavedModelResultAvailableError, UnreconciledOperationError):
            with self.photos.database.operation_lock(operation_lock_name):
                saved_result = self._reuse_saved_photo_analysis(
                    photo, job_id, provider, analysis_context, force_recompute=force_recompute,
                )
            if saved_result is None:
                raise
            return saved_result
        total_cost = cost
        try:
            result = self._save_result(
                photo_id=photo_id,
                job_id=job_id,
                stage="single",
                provider=actual_provider,
                model=actual_model,
                result=result,
                raw=raw,
                photo=photo,
                scoring_version_id=scoring_version_id,
                schema_kind="full",
                score_kind=SEMANTIC_SCORE_KIND,
                prompt_version=prompt_version,
                analysis_fingerprint=analysis_fingerprint,
                analysis_spec_json=analysis_spec_json,
                vision_request_fingerprint=request_fingerprint,
                vision_input_spec_json=input_spec_json,
            )
        except Exception as persist_error:
            self._trace_write(
                "complete_run",
                ai_trace_id,
                status="FAILED",
                error_code="ANALYSIS-PERSIST-FAILED",
                error_message=str(persist_error),
            )
            raise
        persisted_at = datetime.now(timezone.utc).isoformat()
        self._trace_write(
            "complete_run",
            ai_trace_id,
            status="SUCCESS",
            final_result=result,
            scoring_completed_at=persisted_at,
            result_persisted_at=persisted_at,
        )
        record_force(actual_provider, actual_model)
        return {
            "analysis": result,
            "stage": "cache" if cache_hit else "single",
            "_actual_cost": total_cost,
        }
