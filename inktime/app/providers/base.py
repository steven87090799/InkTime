from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any


def request_definitely_not_sent(error: Exception) -> bool:
    """Only explicit boundary evidence can authorize releasing paid work."""
    if any(bool(getattr(error, key, False)) for key in
           ("ambiguous", "vision_started", "request_started")):
        return False
    if getattr(error, "not_sent", False):
        return True
    if hasattr(error, "child_started") and not error.child_started:
        return True
    return all(getattr(error, key, None) is False for key in
               ("ambiguous", "vision_started", "request_started"))


MAX_BATCH_RESULT_BYTES = 256 * 1024 * 1024


def openai_request_rejected(provider, error: Exception) -> bool:
    """A definite refusal permits retry; a timeout/unknown response never does."""
    status = (getattr(error, "http_status", None)
              or getattr(getattr(error, "call_trace", None), "http_status", None))
    return (getattr(provider, "kind", "") == "openai"
            and status in {400, 401, 402, 403, 404, 413, 422, 429}
            and not getattr(error, "ambiguous", False))


def compatible_rejection_confirmed(provider, error: Exception) -> bool:
    """Only a structured pre-execution refusal can settle a compatible call."""
    if getattr(provider, "kind", "") not in {"openrouter", "openai_compatible"}:
        return False
    if getattr(error, "ambiguous", False):
        return False
    info = getattr(error, "response_info", {}) or {}
    return bool(info.get("pre_execution_refusal") is True and getattr(error, "http_status", 0) in {400, 401, 402, 403, 404, 413, 422, 429})


def provider_process_timeout(provider) -> float:
    """Allow connection setup and child startup beyond the HTTP read timeout."""
    timeout = float(getattr(provider, "timeout", 120))
    return timeout + min(10.0, timeout) + 5.0


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_tokens: int = 0
    provider_reported_cost: float | None = None
    tokens_reported: bool = True


@dataclass(frozen=True)
class ProviderCallTrace:
    """Sanitized, bounded evidence captured at the transport boundary."""

    endpoint: str | None = None
    api_mode: str | None = None
    http_status: int | None = None
    request_json_sanitized: dict[str, Any] | None = None
    response_raw_sanitized: str | None = None
    request_built_at: str | None = None
    request_started_at: str | None = None
    response_received_at: str | None = None
    completed_at: str | None = None
    provider_request_id: str | None = None
    served_model: str | None = None
    latency_ms: int | None = None


@dataclass(frozen=True)
class ProviderResponse:
    content: str
    usage: Usage
    request_id: str | None = None
    request_metrics: dict[str, Any] | None = None
    served_model: str | None = None
    call_trace: ProviderCallTrace | None = None
    finish_reason: str | None = None
    refusal: str | None = None


class IncompleteProviderResponse(RuntimeError):
    code = "VLM-INCOMPLETE"


def assert_complete_response(response: ProviderResponse) -> None:
    if response.refusal or response.finish_reason in {"length", "content_filter", "max_tokens"}:
        raise IncompleteProviderResponse("Provider 拒答、過濾或截斷；保留回應，不進行文字修復")


def deserialize_response(raw: str) -> ProviderResponse:
    payload = json.loads(raw)
    payload["usage"] = Usage(**payload["usage"])
    if payload.get("call_trace"):
        payload["call_trace"] = ProviderCallTrace(**payload["call_trace"])
    return ProviderResponse(**payload)


@dataclass
class VisionAttemptState:
    """Bound one analysis attempt to at most one image-bearing request."""

    vision_started: bool = False
    vision_completed: bool = False
    repair_attempted: bool = False


class VisionProvider(ABC):
    supports_reasoning_effort = False

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str) -> None:
        self._name = value

    def process_spec(self) -> dict | None:
        """Serializable child construction data, or None for cooperative timeout."""

        return None

    def build_analysis_request_body(
        self,
        *,
        image_path: Path,
        model: str,
        detail: str,
        stage: str,
        max_tokens: int | None = None,
        caption_controls: dict | None = None,
        reasoning_effort: str | None = None,
        provider_request_context_id: str | None = None,
    ) -> dict:
        raise NotImplementedError("Provider 未實作共用分析 Request Body Builder")

    def upload_batch_file(self, path: Path, *, remote_filename: str | None = None) -> str:
        raise NotImplementedError("Provider 不支援 Batch File Upload")

    def create_batch(
        self,
        input_file_id: str,
        *,
        completion_window: str = "24h",
        metadata: dict | None = None,
        output_expires_after_seconds: int | None = None,
    ) -> dict:
        raise NotImplementedError("Provider 不支援 Batch Create")

    def retrieve_batch(self, batch_id: str) -> dict:
        return self.poll_batch(batch_id)

    def retrieve_file(self, file_id: str) -> dict:
        raise NotImplementedError("Provider 不支援 Batch File Metadata Recovery")

    def download_file_content(self, file_id: str, destination: Path) -> Path:
        raise NotImplementedError("Provider 不支援 Batch File Download")

    def delete_remote_file(self, file_id: str) -> dict:
        raise NotImplementedError("Provider 不支援 Remote File Delete")

    def estimate_batch_cost(self, model: str, usage: Usage) -> float | None:
        """Use provider pricing when available; compatible providers may override."""

        return self.estimate_cost(model, usage)

    @abstractmethod
    def analyze(
        self,
        *,
        image_path: Path,
        model: str,
        detail: str,
        stage: str,
        max_tokens: int | None = None,
        caption_controls: dict | None = None,
        reasoning_effort: str | None = None,
        vision_attempt: VisionAttemptState | None = None,
        provider_request_context_id: str | None = None,
    ) -> ProviderResponse:
        raise NotImplementedError

    @abstractmethod
    def repair_json(
        self,
        *,
        invalid_content: str,
        validation_error: str,
        model: str,
        immutable_semantic_values: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        stage: str = "single_high",
        caption_controls: dict | None = None,
        provider_request_context_id: str | None = None,
    ) -> ProviderResponse:
        """只傳文字修復 JSON，不得再次上傳圖片。"""
        raise NotImplementedError

    @abstractmethod
    def submit_batch(self, requests: list[dict], *, completion_window: str = "24h") -> str:
        raise NotImplementedError

    @abstractmethod
    def poll_batch(self, batch_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def cancel_batch(self, batch_id: str) -> dict:
        raise NotImplementedError

    @abstractmethod
    def estimate_cost(self, model: str, usage: Usage) -> float | None:
        raise NotImplementedError

    @abstractmethod
    def validate_config(self) -> tuple[bool, str]:
        raise NotImplementedError
