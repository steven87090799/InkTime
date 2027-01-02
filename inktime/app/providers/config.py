"""Provider kind, capability and network-policy contracts.

The API and the worker both use this module so a provider cannot be accepted
by the settings page and then interpreted differently by a child process.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import ipaddress
import json
import math
import re
from typing import Any
from urllib.parse import urlparse


PROVIDER_KINDS = {"openai", "openrouter", "openai_compatible", "ollama"}
OPENROUTER_ROUTING_KEYS = (
    "order",
    "allow_fallbacks",
    "require_parameters",
    "data_collection",
    "zdr",
    "only",
    "ignore",
    "quantizations",
    "sort",
    "preferred_min_throughput",
    "preferred_max_latency",
    "max_price",
    "enforce_distillable_text",
)
OPENROUTER_OPTION_KEYS = set(OPENROUTER_ROUTING_KEYS) | {
    "http_referer",
    "app_title",
    "session_sticky",
    "allow_private_http",
    "daily_free_first",
    "free_only",
}
GENERIC_OPTION_KEYS = {"allow_private_http"}
OPENAI_OPTION_KEYS = GENERIC_OPTION_KEYS | {"api_mode", "organization_id", "project_id", "reasoning_effort"}


@dataclass(frozen=True)
class ProviderCapabilities:
    vision: bool
    batch: bool
    json_schema: bool
    reasoning: bool


def capabilities_for(kind: str, *, supports_json_schema: bool = True) -> ProviderCapabilities:
    normalized = str(kind or "").strip().lower()
    if normalized not in PROVIDER_KINDS:
        raise ValueError(f"PROVIDER-001 不支援的 Provider kind：{normalized or '空白'}")
    if normalized == "ollama":
        return ProviderCapabilities(True, False, bool(supports_json_schema), False)
    if normalized == "openrouter":
        return ProviderCapabilities(True, False, bool(supports_json_schema), True)
    return ProviderCapabilities(
        True,
        normalized in {"openai", "openai_compatible"},
        bool(supports_json_schema),
        normalized == "openai",
    )


def _bounded_string(value: Any, field: str, maximum: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > maximum
        or any(ord(char) < 0x20 or ord(char) == 0x7f for char in value)
    ):
        raise ValueError(f"PROVIDER-002 {field} 必須是 1 至 {maximum} 字元字串")
    return value.strip()


def _bounded_strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 50 or any(not isinstance(item, str) for item in value):
        raise ValueError(f"PROVIDER-003 {field} 必須是最多 50 項的字串陣列")
    result = [_bounded_string(item, f"{field}[]", 100) for item in value]
    if len(set(result)) != len(result):
        raise ValueError(f"PROVIDER-004 {field} 不可有重複值")
    return result


def _nonnegative_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"PROVIDER-005 {field} 必須是非負數")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"PROVIDER-005 {field} 必須是有限非負數")
    return result


def _nonnegative_number_or_percentiles(value: Any, field: str) -> float | dict[str, float]:
    if not isinstance(value, dict):
        return _nonnegative_number(value, field)
    allowed = {"p50", "p75", "p90", "p99"}
    if not value or set(value) - allowed:
        raise ValueError(f"PROVIDER-005 {field} 必須是非負數或 p50/p75/p90/p99 object")
    return {str(name): _nonnegative_number(item, f"{field}.{name}") for name, item in value.items()}


def effective_provider_kind(kind: str, base_url: str | None = None) -> str:
    """Resolve legacy OpenAI-compatible rows to their real OpenRouter contract."""

    normalized_kind = str(kind or "").strip().lower()
    if normalized_kind == "openai_compatible" and base_url is not None and is_openrouter_base_url(base_url):
        return "openrouter"
    return normalized_kind


def validate_model_id(
    kind: str,
    model: Any,
    *,
    base_url: str | None = None,
    required: bool = False,
) -> str:
    """Validate a model identifier before an external Provider request."""

    if model is not None and not isinstance(model, str):
        raise ValueError("PROVIDER-021 model 必須是字串")
    value = str(model or "").strip()
    if not value:
        if required:
            raise ValueError("PROVIDER-021 model 不可空白")
        return ""
    if len(value) > 200 or any(ord(char) < 0x20 or ord(char) == 0x7f for char in value):
        raise ValueError("PROVIDER-021 model 必須是 1 至 200 字元且不可包含控制字元")
    if effective_provider_kind(kind, base_url) == "openrouter" and (
        "/" not in value
        or value.startswith("/")
        or value.endswith("/")
        or any(char.isspace() for char in value)
    ):
        raise ValueError(
            "PROVIDER-021 OpenRouter 模型 ID 必須包含 provider 前綴，"
            "例如 openrouter/free 或 openai/gpt-4o"
        )
    return value


def normalize_options(kind: str, options: Any, *, base_url: str | None = None) -> dict[str, Any]:
    normalized_kind = effective_provider_kind(kind, base_url)
    if normalized_kind not in PROVIDER_KINDS:
        raise ValueError(f"PROVIDER-001 不支援的 Provider kind：{normalized_kind or '空白'}")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("PROVIDER-006 options 必須是 JSON object")
    allowed = (OPENROUTER_OPTION_KEYS if normalized_kind == "openrouter" else
               OPENAI_OPTION_KEYS if normalized_kind == "openai" else GENERIC_OPTION_KEYS)
    unknown = sorted(set(options) - allowed)
    if unknown:
        raise ValueError(f"PROVIDER-007 options 含未知欄位：{', '.join(map(str, unknown))}")
    result: dict[str, Any] = {}
    for key, value in options.items():
        if key in {"organization_id", "project_id"}:
            result[key] = _bounded_string(value, key, 200)
        elif key == "api_mode":
            if value not in {"responses", "chat_completions"}:
                raise ValueError("PROVIDER-023 api_mode 必須是 responses 或 chat_completions")
            result[key] = value
        elif key == "reasoning_effort":
            if value not in {"none", "low", "medium", "high", "xhigh", "max"}:
                raise ValueError("PROVIDER-023 不支援的 reasoning_effort")
            result[key] = value
        elif key in {
            "allow_fallbacks",
            "require_parameters",
            "zdr",
            "session_sticky",
            "allow_private_http",
            "enforce_distillable_text",
            "daily_free_first",
            "free_only",
        }:
            if type(value) is not bool:
                raise ValueError(f"PROVIDER-008 {key} 必須是 JSON Boolean")
            result[key] = value
        elif key in {"order", "only", "ignore", "quantizations"}:
            result[key] = _bounded_strings(value, key)
        elif key == "data_collection":
            if value not in {"allow", "deny"}:
                raise ValueError("PROVIDER-009 data_collection 必須是 allow 或 deny")
            result[key] = value
        elif key == "sort":
            if not (isinstance(value, str) and value in {"price", "throughput", "latency"}) and not (
                isinstance(value, dict) and set(value) <= {"by", "partition"}
            ):
                raise ValueError("PROVIDER-010 sort 必須是 price、throughput、latency 或合法 sort object")
            if isinstance(value, dict):
                if not isinstance(value.get("by"), str) or value["by"] not in {"price", "throughput", "latency"}:
                    raise ValueError("PROVIDER-010 sort.by 不合法")
                if "partition" in value and (not isinstance(value["partition"], str) or value["partition"] not in {"none", "model", "provider"}):
                    raise ValueError("PROVIDER-010 sort.partition 不合法")
                result[key] = dict(value)
            else:
                result[key] = value
        elif key in {"preferred_min_throughput", "preferred_max_latency"}:
            result[key] = _nonnegative_number_or_percentiles(value, key)
        elif key == "max_price":
            allowed_price_fields = {"prompt", "completion", "request", "image"}
            if not isinstance(value, dict) or not value or set(value) - allowed_price_fields:
                raise ValueError("PROVIDER-011 max_price 必須是 prompt/completion/request/image 數字 object")
            result[key] = {str(name): _nonnegative_number(item, f"max_price.{name}") for name, item in value.items()}
        elif key in {"http_referer", "app_title"}:
            result[key] = _bounded_string(value, key, 512 if key == "http_referer" else 120)
        else:
            raise ValueError(f"PROVIDER-012 未處理的 options 欄位：{key}")
    if "order" in result and ("only" in result or "ignore" in result):
        raise ValueError("PROVIDER-013 OpenRouter order 不可與 only/ignore 同時設定")
    if set(result.get("only", [])) & set(result.get("ignore", [])):
        raise ValueError("PROVIDER-014 OpenRouter only 與 ignore 不可重疊")
    if "http_referer" in result:
        parsed = urlparse(result["http_referer"])
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("PROVIDER-015 http_referer 必須是 HTTPS URL")
    if normalized_kind == "openrouter":
        # Keep routing on endpoints that can honor the requested structured
        # output contract unless an administrator explicitly opts out.
        result.setdefault("require_parameters", True)
        if result.get("free_only"):
            result["max_price"] = {"prompt": 0, "completion": 0, "request": 0, "image": 0}
    return result


def canonical_options(kind: str, options: Any, *, base_url: str | None = None) -> str:
    return json.dumps(
        normalize_options(kind, options, base_url=base_url),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def is_openrouter_base_url(base_url: str) -> bool:
    """Detect an OpenRouter host for compatible-provider migration guidance."""

    try:
        hostname = (urlparse(str(base_url or "").strip()).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return hostname == "openrouter.ai" or hostname.endswith(".openrouter.ai")


def _is_private_host(host: str) -> bool:
    value = host.strip("[]").lower()
    try:
        address = ipaddress.ip_address(value)
        return address.is_private or address.is_loopback
    except ValueError:
        # Hostname resolution is intentionally not performed here.  A private
        # suffix can be DNS-rebound to a public address between validation and
        # the request, so generic HTTP accepts only literal private IPs.
        return False


def validate_base_url(
    kind: str,
    base_url: str,
    options: Any = None,
    *,
    require_private_http_option: bool = True,
) -> str:
    value = str(base_url or "").strip().rstrip("/")
    if any(ord(char) < 0x20 or ord(char) == 0x7f for char in value):
        raise ValueError("PROVIDER-016 base_url 不可包含控制字元")
    parsed = urlparse(value)
    try:
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("PROVIDER-016 base_url 的 host 或 port 不合法") from exc
    if parsed.scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        raise ValueError("PROVIDER-016 base_url 必須是沒有帳密的完整 http/https URL")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        pass  # Keep configured LAN names available.
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_link_local or address.is_unspecified or address.is_multicast:
            raise ValueError("PROVIDER-018 不允許連線到鏈路本地、未指定位址或群播位址")
    effective_kind = effective_provider_kind(kind, value)
    normalized_options = normalize_options(effective_kind, options)
    if parsed.query or parsed.fragment:
        raise ValueError("PROVIDER-017 base_url 不可包含 query 或 fragment")
    official_urls = {"https://api.openai.com/v1" + suffix
                     for suffix in ("", "/chat/completions", "/responses", "/batches")}
    if effective_kind == "openai" and value not in official_urls:
        raise ValueError("PROVIDER-023 OpenAI 官方 Provider 只允許 https://api.openai.com/v1")
    if parsed.scheme == "http":
        if not _is_private_host(hostname):
            raise ValueError("PROVIDER-018 HTTP 只允許 literal private/loopback IP；請使用 HTTPS")
        if (
            require_private_http_option and not normalized_options.get("allow_private_http", False)
        ):
            raise ValueError("PROVIDER-019 私有網路 HTTP 必須明確設定 allow_private_http=true")
    return value


def model_request_capabilities(kind: str, model: str) -> dict:
    """Provider-specific wire policy; do not impose native rules on compatible hosts."""
    value = str(model).casefold()
    native = kind == "openai"
    o_series = native and bool(re.match(r"^o[1-9](?:-|$)", value))
    modern_gpt = native and bool(re.match(r"^gpt-[56](?:[.-]|$)", value))
    gpt_reasoning = modern_gpt and "-chat" not in value
    original_gpt5 = native and bool(re.fullmatch(r"gpt-5(?:-mini|-nano)?(?:-\d{4}-\d{2}-\d{2})?", value))
    # OpenRouter endpoint capability snapshots (2026-10-13) omit temperature
    # for these models. Keep require_parameters enabled rather than silently
    # routing a request with unsupported optional sampling parameters.
    openrouter_fixed_sampling = kind == "openrouter" and value.partition(":")[0] in {
        "openai/gpt-6-luna", "anthropic/claude-haiku-5.5",
    }
    mandatory_reasoning = o_series or (native and (
        original_gpt5 or value.startswith(("gpt-6-astra", "gpt-6.1-sol"))
        or "-pro" in value or "-codex" in value
    ))
    responses_only = native and ("-pro" in value or "-codex" in value)
    text_only = native and bool(re.match(r"^(?:o1-mini|o3-mini)(?:-|$)", value))
    return {
        "token_parameter": "max_completion_tokens" if o_series or modern_gpt else "max_tokens",
        "temperature": not o_series and not original_gpt5 and not openrouter_fixed_sampling,
        "vision": not text_only,
        "reasoning": o_series or gpt_reasoning,
        "reasoning_none": not mandatory_reasoning,
        "chat_completions": not responses_only,
    }


def provider_revision(
    provider: dict, *, semantic: bool = False, legacy_semantic: bool = False
) -> str:
    """Full operational revision, also the legacy semantic revision."""
    fields = {
        "provider_id": str(provider.get("id") or provider.get("provider_id") or ""),
        "kind": effective_provider_kind(
            str(provider.get("kind") or ""), str(provider.get("base_url") or "")
        ),
        "base_url": str(provider.get("base_url") or ""),
        "options": normalize_options(
            effective_provider_kind(
                str(provider.get("kind") or "openai_compatible"), str(provider.get("base_url") or "")
            ),
            provider.get("options") or {},
        ),
        "supports_vision": bool(provider.get("supports_vision")),
        "supports_batch": bool(provider.get("supports_batch")),
        "supports_json_schema": bool(provider.get("supports_json_schema")),
        "priority": int(provider.get("priority") or 0),
        "rate_limit_rpm": provider.get("rate_limit_rpm"),
        "token_limit_tpm": provider.get("token_limit_tpm"),
        "max_concurrency": int(provider.get("max_concurrency") or 0),
        "timeout_seconds": int(provider.get("timeout_seconds") or 0),
        "cooldown_seconds": int(provider.get("cooldown_seconds") or 0),
    }
    configured_model = str(provider.get("model") or "").strip()
    if configured_model:
        fields["model"] = configured_model
    if semantic:
        # Scheduling policy never changes the image request or its response
        # contract, so enabling free-first must reuse already-paid results.
        semantic_options = fields["options"]
        if isinstance(semantic_options, dict):
            semantic_options.pop("daily_free_first", None)
        # The semantic revision feeds provider_prompt_contract_sha256 and hence
        # the ai_analysis_cache key, so it must contain only inputs that can
        # change the provider's Vision request or JSON contract.  `priority` is
        # pure routing order and `supports_batch` is a capability flag; neither
        # reaches the wire.  Leaving them in meant that re-ordering providers, or
        # enabling Batch mode to save money, silently invalidated every paid
        # analysis already in the cache and re-billed the whole library.
        for key in (
            "rate_limit_rpm",
            "token_limit_tpm",
            "max_concurrency",
            "timeout_seconds",
            "cooldown_seconds",
        ):
            fields.pop(key, None)
        if not legacy_semantic:
            fields.pop("priority", None)
            fields.pop("supports_batch", None)
    payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def provider_analysis_revision(provider: dict) -> str:
    """Preserve a paid-cache alias only if its stored semantics still match.

    Migration 61 stored hashes that included routing priority and Batch support.
    Accept that exact old hash on upgrade, without accepting arbitrary stale
    aliases after a model, endpoint or other wire-affecting change.
    """
    revision = provider.get("analysis_revision")
    semantics = provider.get("analysis_revision_semantics")
    if revision and semantics in {
        provider_revision(provider, semantic=True),
        provider_revision(provider, semantic=True, legacy_semantic=True),
    }:
        return str(revision)
    return provider_revision(provider)
