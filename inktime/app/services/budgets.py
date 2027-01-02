from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import time
import json
from pathlib import Path
from urllib.parse import urlsplit
from ipaddress import ip_address

from inktime.app.db import Database
from inktime.app.providers.base import compatible_rejection_confirmed
from inktime.app.providers.base import Usage, request_definitely_not_sent, openai_request_rejected
from inktime.app.repositories.billable_operations import BillableOperationRepository, paid_operation_lock_name
import hashlib
from inktime.app.repositories.usage import UsageRepository
from inktime.app.repositories.settings import SettingsRepository
from inktime.app.services.usage_periods import usage_periods
from inktime.app.services.openai_budget import OpenAIBudget


class BudgetExceeded(RuntimeError):
    code = "BUDGET-002"


class BudgetService:
    # Age only selects reconciliation candidates. A timeout, restart or overdue
    # Batch does not prove that a remote request was free or has been accounted.
    RESERVATION_MAX_AGE_SECONDS = 24 * 60 * 60

    def __init__(self, database: Database, settings: SettingsRepository) -> None:
        self.database = database
        self.settings = settings
        self.openai = OpenAIBudget(database, settings)

    def _dedicated_lane(self, job_id, provider_id=None):
        if not job_id or not self.openai.enabled():
            return False
        with self.database.session() as connection:
            return connection.execute(
                "SELECT 1 FROM jobs WHERE id=? AND json_extract(settings_json,'$.complementary_lane') "
                "IN ('openai_backfill','openrouter_daily') AND json_array_length(analysis_spec_json,'$.provider_route')=1 "
                "AND json_extract(analysis_spec_json,'$.provider_route[0].complementary_lane')=json_extract(settings_json,'$.complementary_lane') "
                "AND (? IS NULL OR json_extract(analysis_spec_json,'$.provider_route[0].provider_id')=?)", (job_id, provider_id, provider_id),
            ).fetchone() is not None

    def _reservation_cutoff(self) -> str:
        try:
            window = float(
                self.settings.get("budget.reservation_max_age_seconds", self.RESERVATION_MAX_AGE_SECONDS)
            )
        except (TypeError, ValueError):
            window = float(self.RESERVATION_MAX_AGE_SECONDS)
        window = max(600.0, min(window, 7 * 24 * 60 * 60.0))
        return (datetime.now(timezone.utc) - timedelta(seconds=window)).isoformat()

    def expire_stale_reservations(self) -> int:
        """Recover operation reservations only with durable settlement evidence.

        Batch reservations belong to the importer, which knows when every item
        is accounted. Unidentified and ambiguous reservations remain
        reserved; absence of usage is never evidence of zero cost.
        """
        cutoff = self._reservation_cutoff()
        with self.database.transaction(operation="budget_reservation_expiry") as connection:
            return int(
                connection.execute(
                    """UPDATE budget_reservations SET state='released'
                    WHERE state='active' AND created_at<? AND EXISTS (
                        SELECT 1 FROM billable_operations o
                        WHERE o.id IN (budget_reservations.id,
                            CASE WHEN substr(budget_reservations.id,1,7)='vision:'
                                 THEN substr(budget_reservations.id,8) END)
                          AND (o.state='not_sent' OR (
                              o.state IN ('response','completed','approved') AND EXISTS (
                                  SELECT 1 FROM api_usage u WHERE u.operation_id=o.id
                                    AND u.cost_source<>'unknown'
                                    AND COALESCE(u.actual_cost,u.estimated_cost) IS NOT NULL
                              )
                          ))
                    )""",
                    (cutoff,),
                ).rowcount
            )

    @staticmethod
    def _billable_evidence_sql(alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        return f"""(
            COALESCE({prefix}input_tokens,0) > 0 OR COALESCE({prefix}output_tokens,0) > 0
            OR COALESCE({prefix}cached_tokens,0) > 0 OR COALESCE({prefix}reasoning_tokens,0) > 0
            OR COALESCE({prefix}cache_write_tokens,0) > 0 OR COALESCE({prefix}request_body_bytes,0) > 0
            OR COALESCE({prefix}image_bytes,0) > 0 OR COALESCE({prefix}actual_cost,0) > 0
            OR COALESCE({prefix}estimated_cost,0) > 0
            OR {prefix}status IN ('completed','success')
        )"""

    def snapshot(self, job_id: str | None = None, photo_id: str | None = None, *, exclude_reservation=None) -> dict:
        evidence = self._billable_evidence_sql()
        periods = usage_periods(str(self.settings.get("general.timezone", "Asia/Taipei")))
        reserve = max(0.01, min(100.0, float(self.settings.get("budget.unknown_request_reserve", 0.25))))
        with self.database.session() as connection:
            overlap = connection.execute(
                f"""SELECT
                    TOTAL(CASE WHEN julianday(u.started_at)>=julianday(?) AND julianday(u.started_at)<julianday(?)
                               THEN MIN(r.amount,?) ELSE 0 END),
                    TOTAL(CASE WHEN julianday(u.started_at)>=julianday(?) AND julianday(u.started_at)<julianday(?)
                               THEN MIN(r.amount,?) ELSE 0 END)
                    FROM budget_reservations r JOIN api_usage u ON u.operation_id=CASE WHEN substr(r.id,1,7)='vision:' THEN substr(r.id,8) ELSE r.id END
                    WHERE r.state='active' AND r.id IS NOT ?
                      AND u.cost_source='unknown' AND {self._billable_evidence_sql("u")}
                      AND u.provider_id=r.provider_id AND u.job_id IS r.job_id AND u.photo_id IS r.photo_id""",
                (periods["day_start"], periods["day_end"], reserve, periods["month_start"],
                 periods["month_end"], reserve, exclude_reservation),
            ).fetchone()

            def totals(where: str, parameters: tuple = ()) -> tuple[float, int]:
                result = connection.execute(
                    f"SELECT COALESCE(SUM(CASE WHEN cost_source<>'unknown' "
                    f"THEN COALESCE(actual_cost,estimated_cost) ELSE 0 END),0), "
                    f"COALESCE(SUM(CASE WHEN cost_source='unknown' AND {evidence} "
                    f"THEN 1 ELSE 0 END),0) FROM api_usage WHERE {where}",
                    parameters,
                ).fetchone()
                return float(result[0]), int(result[1])

            daily_known, daily_unknown = totals(
                "started_at GLOB '????-??-??*' AND julianday(started_at)>=julianday(?) AND julianday(started_at)<julianday(?)",
                (periods["day_start"], periods["day_end"]),
            )
            monthly_known, monthly_unknown = totals(
                "started_at GLOB '????-??-??*' AND julianday(started_at)>=julianday(?) AND julianday(started_at)<julianday(?)",
                (periods["month_start"], periods["month_end"]),
            )
            photo_known, photo_unknown = totals("photo_id=?", (photo_id,))
            job_known, job_unknown = totals("job_id=?", (job_id,))
            photo_known += float(connection.execute(
                "SELECT COALESCE(SUM(cost),0) FROM usage_cost_archive WHERE photo_id=?", (photo_id,),
            ).fetchone()[0])
            job_known += float(connection.execute(
                "SELECT COALESCE(SUM(cost),0) FROM usage_cost_archive WHERE job_id=?", (job_id,),
            ).fetchone()[0])
            unknown_count = connection.execute(
                f"SELECT COUNT(*) FROM api_usage WHERE cost_source='unknown' AND {evidence}"
            ).fetchone()[0]
            job = (
                connection.execute("SELECT budget_limit FROM jobs WHERE id=?", (job_id,)).fetchone()
                if job_id else None
            )
            reservations = connection.execute(
                "SELECT COALESCE(SUM(amount),0) total, "
                "COALESCE(SUM(CASE WHEN job_id=? THEN amount ELSE 0 END),0) job, "
                "COALESCE(SUM(CASE WHEN photo_id=? THEN amount ELSE 0 END),0) photo "
                "FROM budget_reservations WHERE state='active' AND id IS NOT ?",
                (job_id, photo_id, exclude_reservation),
            ).fetchone()

            batch_share = connection.execute(
                "SELECT TOTAL(r.amount * 1.0 / b.total_items) FROM analysis_batch_items i "
                "JOIN analysis_batches b ON b.id=i.batch_id JOIN budget_reservations r ON r.id='batch:'||b.id "
                "WHERE i.photo_id=? AND r.state='active' AND r.id IS NOT ?",
                (photo_id, exclude_reservation),
            ).fetchone()[0] if photo_id else 0
        job_limit = float(job["budget_limit"]) if job and job["budget_limit"] is not None else None
        snapshot = {
            "daily_known": daily_known,
            "monthly_known": monthly_known,
            "photo_known": photo_known,
            "job_known": job_known,
            "daily_unknown_count": daily_unknown,
            "monthly_unknown_count": monthly_unknown,
            "photo_unknown_count": photo_unknown,
            "job_unknown_count": job_unknown,
            "unknown_count": int(unknown_count),
            "unknown_request_reserve": reserve,
            "daily_effective": daily_known + daily_unknown * reserve + float(reservations["total"]) - overlap[0],
            "monthly_effective": monthly_known + monthly_unknown * reserve + float(reservations["total"]) - overlap[1],
            "daily_unknown_overlap": overlap[0], "monthly_unknown_overlap": overlap[1],
            "overlap_policy": "同一操作保留較高風險金額，批次及未能配對者分列",
            "reserved": float(reservations["total"]),
            # Unknown usage stays visible and contributes to installation-wide
            # daily/monthly risk.  It must not permanently poison one photo or
            # a later Job, especially after routing moves to a different
            # Provider that reports an authoritative cost.
            "photo_effective": photo_known + float(reservations["photo"]) + batch_share,
            "job_effective": job_known + float(reservations["job"]),
            "job_limit": job_limit,
        }
        # Keep the old keys as effective values so existing callers enforce the
        # new reserve model without silently dropping historical fields.
        snapshot.update(
            daily=snapshot["daily_effective"],
            monthly=snapshot["monthly_effective"],
            photo=snapshot["photo_effective"],
            job=snapshot["job_effective"],
        )
        return snapshot

    def assert_restore_reconciled(self) -> None:
        guard = self.database.path.with_suffix(self.database.path.suffix + ".paid-reconciliation-required")
        if guard.exists():
            raise BudgetExceeded("資料庫還原後須先核對供應商帳務與未完成 Batch，請至付費操作對帳頁解除暫停")

    @staticmethod
    def _check_shard(connection, batch_id, amount, maximum):
        # The shard uses a uniform estimate per line. Reuse its immutable
        # item mapping, keeping one financial reservation for the whole shard.
        exceeded = connection.execute(
            """WITH requested AS (
                 SELECT photo_id, COUNT(*) AS n FROM analysis_batch_items WHERE batch_id=? GROUP BY photo_id
               )
               SELECT 1 FROM requested q WHERE q.photo_id IS NULL OR
                 q.n * ? / (SELECT SUM(n) FROM requested)
                 + (SELECT TOTAL(COALESCE(actual_cost,estimated_cost)) FROM api_usage
                    WHERE photo_id=q.photo_id AND cost_source<>'unknown')
                 + (SELECT TOTAL(cost) FROM usage_cost_archive WHERE photo_id=q.photo_id)
                 + (SELECT TOTAL(amount) FROM budget_reservations WHERE photo_id=q.photo_id AND state='active')
                 + (SELECT TOTAL(r.amount*1.0/b.total_items) FROM analysis_batch_items i
                    JOIN analysis_batches b ON b.id=i.batch_id
                    JOIN budget_reservations r ON r.id='batch:'||b.id
                    WHERE i.photo_id=q.photo_id AND b.id<>? AND r.state='active') > ? LIMIT 1""",
            (batch_id, float(amount), batch_id, maximum),
        ).fetchone()
        if exceeded:
            raise BudgetExceeded("Batch 單張預留金額超過可用預算")

    def reserve(self, reservation_id: str, amount: float, *, job_id=None, photo_id=None,
                provider_id=None, batch_owner=None, batch_quote=None) -> None:
        self.assert_restore_reconciled()
        """Serialize projected-budget checks with every new paid reservation."""
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("Invalid budget reservation")
        with self.database.transaction(operation="budget_reserve") as connection:
            prior = connection.execute(
                "SELECT * FROM budget_reservations WHERE id=? AND state='active'", (reservation_id,),
            ).fetchone()
            if prior and (prior["provider_id"], prior["job_id"], prior["photo_id"]) != (provider_id, job_id, photo_id):
                raise BudgetExceeded("原預留身分不符，須先對帳")
            if prior and not batch_owner:
                if amount != prior["amount"]:
                    raise BudgetExceeded("未決請求的預留金額不可改寫")
                return
            limits = self.settings.get_many(
                ["budget.daily_stop", "budget.monthly_stop", "budget.photo_max", "budget.max_tokens", "budget.unknown_request_reserve"],
                defaults={"budget.daily_stop": 10, "budget.monthly_stop": 100, "budget.photo_max": .25,
                          "budget.max_tokens": 8000, "budget.unknown_request_reserve": .25}, fresh=True,
            )
            if photo_id and job_id:
                job = connection.execute(
                    "SELECT settings_json,analysis_spec_json FROM jobs WHERE id=?", (job_id,),
                ).fetchone()
                if job:
                    import json
                    from inktime.app.repositories.photos import PhotoRepository

                    settings = json.loads(job["settings_json"])
                    if not settings.get("force_ai") or settings.get("source") == "ai-mode":
                        policy = json.loads(job["analysis_spec_json"] or "{}").get("ai_execution_policy") or {}
                        keys = ["analysis.ai_daily_photo_limit", "analysis.ai_monthly_photo_limit", "general.timezone"]
                        cfg = self.settings.get_many(keys, fresh=True)
                        def cap(period):
                            live = int(cfg[f"analysis.ai_{period}_photo_limit"] or 0)
                            frozen = int(policy.get(f"{period}_photo_limit") or 0)
                            return min((n for n in (live, frozen) if n > 0), default=0)
                        if not PhotoRepository.available_slots(
                            connection, usage_periods(str(cfg["general.timezone"] or "Asia/Taipei")),
                            cap("daily"), cap("monthly"), photo_id=photo_id,
                        ):
                            raise BudgetExceeded("已達 AI 每日或每月照片上限")
            if batch_owner:
                batch_id = reservation_id.removeprefix("batch:")
                shard = connection.execute(
                    "SELECT * FROM analysis_batches WHERE id=? AND side_effect_owner=? "
                    "AND side_effect_lease_until>? AND remote_batch_id IS NULL "
                    "AND status IN ('uploading','submitting') AND provider_id=? AND job_id IS ? "
                    "AND total_items>0 AND total_items=(SELECT COUNT(*) FROM analysis_batch_items WHERE batch_id=?)",
                    (batch_id, batch_owner, datetime.now(timezone.utc).isoformat(), provider_id, job_id, batch_id),
                ).fetchone()
                if not shard or batch_quote is None:
                    raise BudgetExceeded("Batch 未持有有效送出權限，保留原預留")
                amount = batch_quote(connection, shard, limits) * shard["total_items"]
                if not math.isfinite(amount) or amount < 0:
                    raise BudgetExceeded("Batch 估價無效")
                if limits["budget.photo_max"] > 0:
                    self._check_shard(connection, batch_id, amount, limits["budget.photo_max"])
            native = self.openai.is_openai(provider_id)
            if self.openai.enabled() and native:
                self.openai.assert_reserve(amount, provider_id=provider_id, exclude_reservation=reservation_id)
            dedicated = self._dedicated_lane(job_id, provider_id)
            snapshot = self.snapshot(job_id, photo_id, exclude_reservation=reservation_id)
            if snapshot["job_limit"] is not None and snapshot["job_effective"] + amount > snapshot["job_limit"]:
                raise BudgetExceeded("付費請求預留金額超過工作預算")
            for current, maximum in (
                (snapshot["daily_effective"], 0 if dedicated else float(limits["budget.daily_stop"])),
                (snapshot["monthly_effective"], 0 if dedicated else float(limits["budget.monthly_stop"])),
                (snapshot["photo_effective"], float(limits["budget.photo_max"]) if photo_id else 0),
                (snapshot["job_effective"], snapshot["job_limit"] or 0),
            ):
                if maximum > 0 and current + amount > maximum:
                    raise BudgetExceeded("付費請求預留金額超過可用預算")
            connection.execute(
                "INSERT INTO budget_reservations(id,amount,job_id,photo_id,state,created_at,provider_id,provider_kind) "
                "VALUES (?,?,?,?,'active',?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "amount=excluded.amount,job_id=excluded.job_id,photo_id=excluded.photo_id,state='active',created_at=excluded.created_at,provider_id=excluded.provider_id,provider_kind=excluded.provider_kind",
                (reservation_id, amount, job_id, photo_id, datetime.now(timezone.utc).isoformat(), provider_id,
                 "openai" if native else "other" if provider_id else None),
            )

    def release(self, reservation_id: str) -> None:
        with self.database.session() as connection:
            connection.execute("UPDATE budget_reservations SET state='released' WHERE id=?", (reservation_id,))

    def estimate_reserve(self, provider, model: str, *, output_tokens: int, batch: bool = False) -> float:
        floor = max(0.01, float(self.settings.get("budget.unknown_request_reserve", 0.25)))
        estimate = (provider.estimate_batch_cost if batch else provider.estimate_cost)(
            model, Usage(input_tokens=max(8000, int(self.settings.get("budget.max_tokens", 8000))),
                         output_tokens=output_tokens),
        )
        if estimate is not None and math.isfinite(estimate) and estimate > 0:
            return float(estimate)
        kind = getattr(provider, "kind", None)
        options = getattr(provider, "options", {}) or {}
        caps = options.get("max_price", {})
        if kind == "ollama":
            try:
                host = urlsplit(str(getattr(provider, "base_url", ""))).hostname or ""
                if host == "localhost" or ip_address(host).is_loopback:
                    return 0.0
            except ValueError:
                pass
            return floor
        if (kind == "openrouter" and options.get("free_only")
                                 and all(caps.get(key) == 0 for key in ("prompt", "completion", "request", "image"))):
            return 0.0
        return floor

    def call(self, provider, method: str, **kwargs):
        """Shared paid-call gate for diagnostics and live benchmark subrequests."""
        if getattr(provider, "kind", None) == "openai" and not self.openai.is_openai(getattr(provider, "provider_id", None)):
            raise BudgetExceeded("原生 OpenAI 請求缺少有效的 Provider 帳戶 ID，未送出請求")
        function = getattr(provider, method)
        if not callable(function):
            raise ValueError("diagnostic provider method must be callable")
        # Retry identity survives new temporary paths and new attempt objects.
        # Only digests reach the ledger. Completed runs can be deliberately repeated.
        inputs = {k: v for k, v in kwargs.items() if k not in {
            "vision_attempt", "provider_request_context_id", "image_path"
        }}
        if kwargs.get("image_path") is not None:
            with Path(kwargs["image_path"]).open("rb") as stream:
                inputs["image_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        signature = json.dumps([getattr(provider, "provider_id", None), provider.name,
                                getattr(provider, "base_url", ""), method, inputs], sort_keys=True)
        content_key = hashlib.sha256(("diagnostic:" + signature).encode()).hexdigest()
        request_key = "diagnostic:" + content_key
        model = str(kwargs["model"])
        operations = BillableOperationRepository(self.database)
        with self.database.operation_lock(paid_operation_lock_name(content_key)):
            operation_id, response = operations.begin(content_key, request_key,
                context={"provider": provider.name, "model": model, "purpose": "diagnostic_" + method})
            reservation_id = "vision:" + operation_id
            if response is None:
                try:
                    self.reserve(reservation_id, self.estimate_reserve(
                        provider, model, output_tokens=int(kwargs.get("max_tokens") or 2048)),
                        provider_id=getattr(provider, "provider_id", None))
                except Exception:
                    operations.finish(operation_id, not_sent=True)
                    raise
                started_at = datetime.now(timezone.utc).isoformat()
                started = time.monotonic()
                try:
                    response = function(**kwargs)
                except Exception as error:
                    if request_definitely_not_sent(error) or (openai_request_rejected(provider, error) or compatible_rejection_confirmed(provider, error)):
                        self.release(reservation_id)
                        if (openai_request_rejected(provider, error) or compatible_rejection_confirmed(provider, error)):
                            operations.finish_rejected(operation_id, error)
                        else:
                            operations.finish(operation_id, not_sent=True)
                    raise
                operations.save_response(operation_id, response)
            else:
                started = time.monotonic()
                with self.database.session() as connection:
                    started_at = connection.execute(
                        "SELECT created_at FROM billable_operations WHERE id=?", (operation_id,)
                    ).fetchone()[0]
            usage = response.usage
            estimated = provider.estimate_cost(str(response.served_model or model), usage) if usage.tokens_reported else None
            actual = usage.provider_reported_cost
            UsageRepository(self.database).record(
                provider=provider.name, provider_id=getattr(provider, "provider_id", None),
                model=str(response.served_model or model), job_id=None, photo_id=None,
                request_type="diagnostic_" + method, tokens_reported=usage.tokens_reported,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens, estimated_cost=estimated, actual_cost=actual,
                started_at=started_at, latency_ms=int((time.monotonic()-started)*1000), status="completed",
                request_id=response.request_id, reasoning_tokens=usage.reasoning_tokens,
                cache_write_tokens=usage.cache_write_tokens, operation_id=operation_id,
                cost_source="provider_reported" if actual is not None else "estimated" if estimated is not None else "unknown",
            )
            # Usage is idempotent by operation_id. Keep the saved response
            # recoverable until the reservation and completion commit together.
            with self.database.transaction() as connection:
                operations.finish(operation_id, connection=connection)
                if actual is not None or estimated is not None:
                    connection.execute(
                        "UPDATE budget_reservations SET state='released' WHERE id=?", (reservation_id,)
                    )
            return response

    def assert_request_allowed(self, job_id: str | None, photo_id: str | None) -> None:
        self.assert_restore_reconciled()
        usage = self.snapshot(job_id, photo_id)
        self.assert_snapshot_allowed(job_id, usage)

    def assert_snapshot_allowed(self, job_id: str | None, usage: dict) -> None:
        dedicated = self._dedicated_lane(job_id)
        checks = (
            (
                usage["daily_effective"],
                0 if dedicated else float(self.settings.get("budget.daily_stop", 10)),
                "每日 API 預算已達停止值",
            ),
            (
                usage["monthly_effective"],
                0 if dedicated else float(self.settings.get("budget.monthly_stop", 100)),
                "每月 API 預算已達停止值",
            ),
            (
                usage["photo_effective"],
                float(self.settings.get("budget.photo_max", 0.25)),
                "單張照片已確認成本達到上限",
            ),
        )
        for current, maximum, message in checks:
            if maximum > 0 and current >= maximum:
                raise BudgetExceeded(message)
        if usage["job_limit"] is not None and usage["job_effective"] >= usage["job_limit"]:
            error = BudgetExceeded("工作預算已達上限")
            error.code = "BUDGET-001"
            raise error
