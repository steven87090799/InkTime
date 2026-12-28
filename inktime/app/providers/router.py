from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
import logging
import threading
import time
from typing import Any

from inktime.app.core.logging import log_event, should_log_rate_limited
from .base import ProviderResponse, Usage, VisionProvider, provider_process_timeout, openai_request_rejected
from .openai_compatible import ProviderHTTPError


LOGGER = logging.getLogger("provider_router")


def _log_debug(message: str, *, event: str, **fields) -> None:
    if not LOGGER.isEnabledFor(logging.DEBUG):
        return
    key = ":".join(
        (
            "provider-router",
            event,
            str(fields.get("provider") or "route")[:64],
            str(fields.get("operation") or "unknown")[:64],
        )
    )
    if should_log_rate_limited(key, interval_seconds=1):
        log_event(LOGGER, logging.DEBUG, message, event=event, **fields)


@dataclass
class ProviderChannel:
    provider: VisionProvider
    priority: int = 100
    max_concurrency: int = 2
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    cooldown_seconds: int = 300
    # Optional per-provider model override.  An empty value intentionally
    # falls back to the frozen/global analysis model for compatibility.
    model: str | None = None
    shared_quota: Any = None
    request_token_reserve: int = 9200
    analysis_revision: str = ""
    daily_free_first: bool = False
    semaphore: threading.BoundedSemaphore = field(init=False)
    request_times: deque = field(default_factory=deque)
    token_events: deque = field(default_factory=deque)
    failures: int = 0
    circuit_until: float = 0

    def __post_init__(self):
        self.semaphore = threading.BoundedSemaphore(max(1, self.max_concurrency))


class FailoverVisionProvider(VisionProvider):
    def __init__(self, channels: list[ProviderChannel], failure_threshold: int = 3) -> None:
        if not channels:
            raise ValueError("沒有可用 Provider")
        self.channels = sorted(channels, key=lambda channel: channel.priority)
        self.failure_threshold = failure_threshold
        self._lock = threading.Lock()
        self._local = threading.local()

    @property
    def name(self) -> str:
        channel = getattr(self._local, "channel", None)
        return channel.provider.name if channel else "Provider Router"

    @name.setter
    def name(self, value: str) -> None:
        self._name = value

    @staticmethod
    def _call_kwargs(channel: ProviderChannel, method: str, kwargs: dict) -> dict:
        call_kwargs = dict(kwargs)
        if channel.model and method in {"analyze", "repair_json"}:
            call_kwargs["model"] = channel.model
        return call_kwargs

    @staticmethod
    def _effective_model(channel: ProviderChannel, kwargs: dict) -> str:
        return str(channel.model or kwargs.get("model") or "")

    @staticmethod
    def _prune_quota_events(channel: ProviderChannel, now: float) -> None:
        while channel.request_times and channel.request_times[0] <= now - 60:
            channel.request_times.popleft()
        while channel.token_events and channel.token_events[0][0] <= now - 60:
            channel.token_events.popleft()

    def _can_use_channel_locked(self, channel: ProviderChannel, now: float) -> bool:
        self._prune_quota_events(channel, now)
        if channel.shared_quota is not None:
            return channel.shared_quota.available(channel)
        if channel.circuit_until > now:
            return False
        if channel.requests_per_minute and len(channel.request_times) >= channel.requests_per_minute:
            return False
        if (
            channel.tokens_per_minute
            and sum(event[1] for event in channel.token_events) >= channel.tokens_per_minute
        ):
            return False
        return True

    def _available(self, channel: ProviderChannel) -> bool:
        """Inspect channel state without consuming an RPM slot."""

        with self._lock:
            return self._can_use_channel_locked(channel, time.monotonic())

    def _unavailable(self, channels=None) -> ProviderHTTPError:
        """Only a failed local reservation can authorize queue deferral."""
        delays = []
        now = time.monotonic()
        for channel in self.channels if channels is None else channels:
            deferred = getattr(self._local, "quota_gate_errors", {}).get(id(channel))
            if deferred is not None:
                delays.append(float(deferred.retry_after or 60))
                continue
            if channel.shared_quota is not None:
                delays.append(channel.shared_quota.retry_after(channel))
            elif channel.circuit_until > now:
                delays.append(channel.circuit_until - now)
            elif channel.requests_per_minute and len(channel.request_times) >= channel.requests_per_minute:
                delays.append(max(1.0, channel.request_times[0] + 60 - now))
            else:
                delays.append(5.0)
        for channel in self.channels if channels is None else channels:
            deferred = getattr(self._local, "quota_gate_errors", {}).get(id(channel))
            if deferred is not None and float(deferred.retry_after or 60) == min(delays):
                return deferred
        return ProviderHTTPError(
            "Provider 暫時不可用；照片保留排隊，等待冷卻或額度恢復",
            "VLM-005", retry_after=max(1.0, min(delays, default=60.0)),
            ambiguous=False, vision_started=False, request_started=False,
        )

    @staticmethod
    def _free_model(channel: ProviderChannel) -> bool:
        return channel.model == "openrouter/free" or str(channel.model or "").endswith(":free")

    @staticmethod
    def _same_account(first: ProviderChannel, second: ProviderChannel) -> bool:
        base_url = getattr(first.provider, "base_url", "")
        api_key = getattr(first.provider, "api_key", "")
        return bool(base_url and api_key and base_url == getattr(second.provider, "base_url", "")
                    and api_key == getattr(second.provider, "api_key", ""))

    def _daily_free_gate(self, channel: ProviderChannel) -> None:
        if getattr(channel.provider, "options", {}).get("free_only"):
            guard = getattr(channel.provider, "assert_free_model", None)
            quota_reader = getattr(channel.provider, "free_daily_quota", None)
            if not callable(guard) or not callable(quota_reader):
                raise ProviderHTTPError("免費補齊 Provider 缺少價格或額度檢查", "BACKFILL-FREE-GUARD",
                                        request_started=False, vision_started=False)
            guard(str(channel.model or ""))
            quota = quota_reader()
            if quota["remaining"] == 0:
                raise ProviderHTTPError(
                    "當日免費額度已用完；照片保留佇列等待下一個 UTC 日",
                    "VLM-005", retry_after=max(1.0, 86400 - time.time() % 86400),
                    ambiguous=False, vision_started=False, request_started=False,
                )
            return
        if not channel.daily_free_first:
            return
        free = channel if self._free_model(channel) else next(
            (candidate for candidate in self.channels
             if candidate.daily_free_first and self._free_model(candidate)
             and self._same_account(candidate, channel)), None,
        )
        if free is None:
            raise ProviderHTTPError("CONFIG_INVALID 付費接續缺少相同帳號的免費 Provider", "CONFIG_INVALID")
        quota_reader = getattr(free.provider, "free_daily_quota", None)
        if not callable(quota_reader):
            raise ProviderHTTPError("CONFIG_INVALID Provider 不支援每日免費額度查詢", "CONFIG_INVALID")
        quota = quota_reader()
        if self._free_model(channel) and quota["remaining"] == 0:
            raise ProviderHTTPError(
                "OpenRouter 當日免費額度已用完，等待下一個 UTC 日或已設定的付費接續",
                "VLM-005", retry_after=max(1.0, 86400 - time.time() % 86400),
                ambiguous=False, vision_started=False, request_started=False,
            )
        if not self._free_model(channel) and quota["remaining"] > 0:
            getattr(self._local, "quota_gate_errors", {}).pop(id(free), None)
            waiting = self._unavailable([free])
            waiting.args = ("免費額度尚未用完，付費接續保持關閉；等待免費 Provider 恢復",)
            raise waiting

    def _cancel_local_reservation(self, channel: ProviderChannel) -> None:
        """Quota lookup rejected dispatch: no model request or circuit outcome."""
        try:
            with self._lock:
                if channel.shared_quota is not None:
                    identifier = getattr(self._local, "quota_reservations", {}).pop(id(channel), None)
                    if identifier is not None:
                        channel.shared_quota.cancel(identifier)
                else:
                    slot = getattr(self._local, "request_slots", {}).pop(id(channel), None)
                    if slot is not None:
                        channel.request_times.remove(slot)
        finally:
            channel.semaphore.release()

    def _reserve_request_slot(self, channel: ProviderChannel) -> bool:
        """Consume RPM only after a semaphore permit is available."""

        with self._lock:
            now = time.monotonic()
            if channel.shared_quota is not None:
                reservation = channel.shared_quota.acquire(channel)
                if reservation is None:
                    return False
                reservations = getattr(self._local, "quota_reservations", {})
                reservations[id(channel)] = reservation
                self._local.quota_reservations = reservations
                return True
            if not self._can_use_channel_locked(channel, now):
                return False
            channel.request_times.append(now)
            slots = getattr(self._local, "request_slots", {})
            slots[id(channel)] = now
            self._local.request_slots = slots
            return True

    def candidate_channels(self, *, excluded: set[str] | None = None) -> list[ProviderChannel]:
        """Return identities that are currently eligible for network work.

        This remains the compatibility API for direct router callers.  It is
        deliberately *not* suitable for cache lookup because it filters
        circuit-, rate-, and token-limited channels.
        """
        excluded = excluded or set()
        now = time.monotonic()
        result: list[ProviderChannel] = []
        with self._lock:
            for channel in self.channels:
                while channel.request_times and channel.request_times[0] <= now - 60:
                    channel.request_times.popleft()
                while channel.token_events and channel.token_events[0][0] <= now - 60:
                    channel.token_events.popleft()
                provider_identity = str(getattr(channel.provider, "provider_id", channel.provider.name))
                if provider_identity in excluded or channel.circuit_until > now:
                    continue
                if channel.requests_per_minute and len(channel.request_times) >= channel.requests_per_minute:
                    continue
                if (
                    channel.tokens_per_minute
                    and sum(event[1] for event in channel.token_events) >= channel.tokens_per_minute
                ):
                    continue
                result.append(channel)
        return result

    def route_channels(self, *, excluded: set[str] | None = None) -> list[ProviderChannel]:
        """Return Frozen Route identities without inspecting network state.

        Cache identity is a configured provider identity, not a promise that a
        network request can currently be made.  This method neither consumes
        quotas nor acquires permits, and never filters a channel for an open
        circuit, RPM, TPM, or semaphore state.
        """
        excluded = excluded or set()
        with self._lock:
            return [
                channel
                for channel in self.channels
                if str(getattr(channel.provider, "provider_id", channel.provider.name)) not in excluded
            ]

    def acquire_channel(self, channel: ProviderChannel) -> bool:
        """Reserve RPM and network concurrency only for the cache owner."""
        errors = getattr(self._local, "quota_gate_errors", {})
        errors.pop(id(channel), None)
        self._local.quota_gate_errors = errors
        if not channel.semaphore.acquire(blocking=False):
            return False
        try:
            reserved = self._reserve_request_slot(channel)
        except BaseException:
            channel.semaphore.release()
            raise
        if reserved:
            self._local.channel = channel
            try:
                self._daily_free_gate(channel)
            except ProviderHTTPError as exc:
                self._cancel_local_reservation(channel)
                if exc.code == "VLM-005":
                    errors[id(channel)] = exc
                    return False
                raise
            except Exception:
                self._cancel_local_reservation(channel)
                raise
            return True
        channel.semaphore.release()
        return False

    def select_channel(self, *, excluded: set[str] | None = None) -> ProviderChannel:
        """Reserve the concrete provider that will own one cache key.

        Cache identity must never be the synthetic router name.  Keeping the
        reservation here also preserves the router's concurrency and circuit
        breaker guarantees for callers that need to inspect the provider before
        making a request.
        """
        excluded = excluded or set()
        for channel in self.channels:
            if str(getattr(channel.provider, "provider_id", channel.provider.name)) in excluded:
                continue
            if self.acquire_channel(channel):
                return channel
        raise self._unavailable()

    def release_channel(
        self,
        channel: ProviderChannel,
        *,
        usage: Usage | None = None,
        error: Exception | None = None,
    ) -> None:
        """Complete a reservation acquired by :meth:`select_channel`."""
        with self._lock:
            if error is not None:
                channel.failures += 1
                retry_after = getattr(error, "retry_after", None)
                if channel.failures >= self.failure_threshold or retry_after:
                    channel.circuit_until = time.monotonic() + max(
                        float(retry_after or 0), channel.cooldown_seconds
                    )
            else:
                channel.failures = 0
                if usage is not None:
                    used_tokens = usage.input_tokens + usage.output_tokens
                    if used_tokens:
                        channel.token_events.append((time.monotonic(), used_tokens))
        try:
            if channel.shared_quota is not None:
                identifier = getattr(self._local, "quota_reservations", {}).pop(id(channel), None)
                if identifier is not None:
                    channel.shared_quota.release(
                        identifier, channel, usage=usage, error=error, failure_threshold=self.failure_threshold,
                    )
        finally:
            getattr(self._local, "request_slots", {}).pop(id(channel), None)
            channel.semaphore.release()

    def _execute(self, method: str, *, before_attempt=None, **kwargs) -> ProviderResponse:
        last_error: Exception | None = None
        _log_debug(
            "Provider route started",
            event="provider_route_started",
            operation=method,
            model=str(kwargs.get("model") or ""),
            stage=str(kwargs.get("stage") or ""),
            details={"candidate_count": len(self.channels)},
        )
        for channel in self.channels:
            if not self.acquire_channel(channel):
                continue
            self._local.channel = channel
            vision_state = kwargs.get("vision_attempt")
            vision_started_before = bool(getattr(vision_state, "vision_started", False))
            if before_attempt is not None:
                try:
                    before_attempt(channel.provider, self._effective_model(channel, kwargs))
                except BaseException:
                    self._cancel_local_reservation(channel)
                    raise
            try:
                response = getattr(channel.provider, method)(
                    **self._call_kwargs(channel, method, kwargs)
                )
            except Exception as exc:
                last_error = exc
                self.release_channel(channel, error=exc)
                rejected = openai_request_rejected(channel.provider, exc)
                if rejected and vision_state is not None:
                    # This refusal added no execution uncertainty. Restore the
                    # incoming marker instead of attributing it to the next
                    # channel's pre-request budget/availability failure.
                    vision_state.vision_started = vision_started_before
                side_effect_unknown = any(bool(getattr(exc, field, False))
                                          for field in ("vision_started", "request_started", "ambiguous"))
                if side_effect_unknown and not rejected:
                    raise
                if should_log_rate_limited(
                    f"provider-failover:{channel.provider.name}:{method}",
                    interval_seconds=5,
                ):
                    log_event(
                        LOGGER,
                        logging.WARNING,
                        "Provider candidate failed; failover will continue",
                        event="provider_failover_started",
                        error_code=str(getattr(exc, "code", "VLM-005")),
                        provider=channel.provider.name,
                        provider_id=str(
                            getattr(channel.provider, "provider_id", channel.provider.name)
                        ),
                        operation=method,
                        failure_class=type(exc).__name__,
                        retryable=True,
                        ambiguous=False,
                    )
                continue
            self.release_channel(channel, usage=response.usage)
            _log_debug(
                "Provider candidate selected",
                event="provider_candidate_selected",
                provider=channel.provider.name,
                provider_id=str(getattr(channel.provider, "provider_id", channel.provider.name)),
                operation=method,
                model=self._effective_model(channel, kwargs),
                details={"priority": channel.priority},
            )
            return response
        if last_error:
            if should_log_rate_limited(f"provider-route-exhausted:{method}", interval_seconds=5):
                log_event(
                    LOGGER,
                    logging.ERROR,
                    "Provider route exhausted",
                    event="provider_route_exhausted",
                    error_code=str(getattr(last_error, "code", "VLM-005")),
                    operation=method,
                    failure_class=type(last_error).__name__,
                    retryable=False,
                )
            raise last_error
        if should_log_rate_limited(f"provider-route-unavailable:{method}", interval_seconds=5):
            log_event(
                LOGGER,
                logging.ERROR,
                "Provider route exhausted without an available candidate",
                event="provider_route_exhausted",
                error_code="VLM-005",
                operation=method,
                retryable=True,
            )
        raise self._unavailable()

    def _execute_sticky(
        self,
        channel: ProviderChannel,
        method: str,
        *,
        boundary=None,
        **kwargs,
    ) -> ProviderResponse:
        """Run one request on a selected channel without failover."""

        if not self.acquire_channel(channel):
            error = self._unavailable([channel])
            error.args = ("指定 Provider 暫時不可用；照片保留排隊，等待冷卻或額度恢復",)
            raise error
        self._local.channel = channel
        try:
            call_kwargs = self._call_kwargs(channel, method, kwargs)
            if boundary is None:
                response = getattr(channel.provider, method)(**call_kwargs)
            else:
                specification = channel.provider.process_spec()
                if specification is None:
                    boundary.record_cooperative()
                    response = getattr(channel.provider, method)(**call_kwargs)
                else:
                    response = boundary.call_provider(
                        specification,
                        method,
                        timeout_seconds=provider_process_timeout(channel.provider),
                        kwargs=call_kwargs,
                    )
        except Exception as exc:
            self.release_channel(channel, error=exc)
            raise
        self.release_channel(channel, usage=response.usage)
        return response

    def analyze(self, **kwargs) -> ProviderResponse:
        return self._execute("analyze", **kwargs)

    def analyze_isolated(self, boundary, **kwargs) -> ProviderResponse:
        """Keep routing/rate-limit state in the parent; isolate only SDK HTTP."""

        last_error: Exception | None = None
        for channel in self.channels:
            if not self.acquire_channel(channel):
                continue
            self._local.channel = channel
            try:
                call_kwargs = self._call_kwargs(channel, "analyze", kwargs)
                specification = channel.provider.process_spec()
                if specification is None:
                    boundary.record_cooperative()
                    response = channel.provider.analyze(**call_kwargs)
                else:
                    response = boundary.call_provider(
                        specification,
                        "analyze",
                        timeout_seconds=provider_process_timeout(channel.provider),
                        kwargs=call_kwargs,
                    )
            except Exception as exc:
                last_error = exc
                self.release_channel(channel, error=exc)
                if bool(getattr(exc, "vision_started", False)) or bool(
                    getattr(exc, "request_started", False)
                ) or bool(getattr(exc, "ambiguous", False)):
                    raise
                continue
            self.release_channel(channel, usage=response.usage)
            return response
        if last_error:
            raise last_error
        raise self._unavailable()

    def repair_json(self, **kwargs) -> ProviderResponse:
        channel = getattr(self._local, "channel", None)
        if channel is None:
            return self._execute("repair_json", **kwargs)
        return self._execute_sticky(channel, "repair_json", **kwargs)

    def repair_json_isolated(self, boundary, **kwargs) -> ProviderResponse:
        channel = getattr(self._local, "channel", None)
        if channel is None:
            return self._execute("repair_json", **kwargs)
        return self._execute_sticky(channel, "repair_json", boundary=boundary, **kwargs)

    def submit_batch(self, batch_requests, completion_window="24h") -> str:
        raise ProviderHTTPError(
            "舊 Batch 捷徑已停用；請使用持久化 BatchAnalysisService lifecycle",
            "BATCH-LIFECYCLE-REQUIRED",
        )

    def _batch_provider(self):
        channel = getattr(self._local, "channel", None)
        return channel.provider if channel is not None else self.channels[0].provider

    @property
    def supports_prompt_version(self) -> bool:
        return bool(getattr(self._batch_provider(), "supports_prompt_version", False))

    @property
    def supports_photo_context(self) -> bool:
        return bool(getattr(self._batch_provider(), "supports_photo_context", False))

    def upload_batch_file(self, path: Path, *, remote_filename: str | None = None) -> str:
        provider = self._batch_provider()
        result = provider.upload_batch_file(path, remote_filename=remote_filename)
        return str(result)

    def build_analysis_request_body(self, **kwargs) -> dict:
        return self._batch_provider().build_analysis_request_body(**kwargs)

    def create_batch(
        self,
        input_file_id: str,
        *,
        completion_window: str = "24h",
        metadata: dict | None = None,
        output_expires_after_seconds: int | None = None,
    ) -> dict:
        return self._batch_provider().create_batch(
            input_file_id,
            completion_window=completion_window,
            metadata=metadata,
            output_expires_after_seconds=output_expires_after_seconds,
        )

    def poll_batch(self, batch_id: str) -> dict:
        return self._batch_provider().retrieve_batch(batch_id)

    def retrieve_batch(self, batch_id: str) -> dict:
        return self._batch_provider().retrieve_batch(batch_id)

    def retrieve_file(self, file_id: str) -> dict:
        return self._batch_provider().retrieve_file(file_id)

    def cancel_batch(self, batch_id: str) -> dict:
        return self._batch_provider().cancel_batch(batch_id)

    def download_file_content(self, file_id: str, destination: Path) -> Path:
        return self._batch_provider().download_file_content(file_id, destination)

    def delete_remote_file(self, file_id: str) -> dict:
        return self._batch_provider().delete_remote_file(file_id)

    def estimate_cost(self, model: str, usage: Usage) -> float | None:
        channel = getattr(self._local, "channel", self.channels[0])
        return channel.provider.estimate_cost(model, usage)

    def estimate_batch_cost(self, model: str, usage: Usage) -> float | None:
        channel = getattr(self._local, "channel", self.channels[0])
        return channel.provider.estimate_batch_cost(model, usage)

    def validate_config(self) -> tuple[bool, str]:
        results = [channel.provider.validate_config() for channel in self.channels]
        return (any(result[0] for result in results), "；".join(result[1] for result in results))

    def close(self) -> None:
        """Release all HTTP sessions deterministically after a worker job."""
        for channel in self.channels:
            close = getattr(channel.provider, "close", None)
            if callable(close):
                close()
