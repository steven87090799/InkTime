"""Frozen, non-sensitive analysis plans and stable SHA-256 fingerprints."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence


VISION_INPUT_VERSION = "vision-input-v3"
PROVIDER_PROMPT_CONTRACT_VERSION = "provider-prompt-contract-v3"
AI_IMAGE_JPEG_QUALITY = 88
SCHEMA_VERSION = 6
REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
SINGLE_ANALYSIS_STRATEGIES = {"single", "single_high", "high_quality"}
LEGACY_ANALYSIS_STRATEGIES = {"custom", "low_cost", "smart", "smart_two_stage"}
REPAIR_TOKEN_CAP = 1200
DEFAULT_ANALYSIS_TOKEN_CAP = 512
FULL_ANALYSIS_TOKEN_CAP = 1200


def analysis_output_token_cap(settings) -> int:
    """One output ceiling for request building, Batch and cost preview."""
    global_cap = int(settings.get("budget.max_tokens", 8000)) if settings else 8000
    requested_cap = int(settings.get("budget.full_analysis_max_tokens", DEFAULT_ANALYSIS_TOKEN_CAP)) if settings else DEFAULT_ANALYSIS_TOKEN_CAP
    return max(256, min(global_cap, requested_cap, FULL_ANALYSIS_TOKEN_CAP))


def repair_output_token_cap(settings) -> int:
    from inktime.app.domain.analysis import REPAIR_TOKEN_CAP
    if settings is None:
        return REPAIR_TOKEN_CAP
    return min(REPAIR_TOKEN_CAP, int(settings.get("budget.max_tokens", 8000)),
               int(settings.get("budget.repair_max_tokens", REPAIR_TOKEN_CAP)))


def effective_analysis_model(settings) -> str:
    analysis_model_value = settings.get("model.analysis_model", None)
    legacy_model_value = settings.get("model.high_model", None)
    # Existing installations may have a customized legacy high model.  A
    # newly inserted canonical default must not silently discard it; once
    # the new key is explicitly customized, it becomes authoritative.
    legacy_is_authoritative = (
        callable(getattr(settings, "is_explicit", None))
        and not settings.is_explicit("model.analysis_model")
        and settings.is_explicit("model.high_model")
    )
    return str(
        (legacy_model_value if legacy_is_authoritative else analysis_model_value)
        or legacy_model_value
        or settings.get("model.low_model", "high-quality-vision")
    )


def request_token_reserve(settings) -> int:
    return max(8000, int(settings.get("budget.max_tokens", 8000))) + analysis_output_token_cap(settings)


def normalize_analysis_strategy(value: Any) -> str:
    """Resolve every cloud strategy to the one-image execution contract."""
    resolved = str(value or "single").strip().casefold()
    if resolved in SINGLE_ANALYSIS_STRATEGIES:
        return "single"
    if resolved in LEGACY_ANALYSIS_STRATEGIES:
        # The old names remain readable at API/job boundaries, but they must not
        # re-enable the removed low-cost -> high-quality image sequence.
        return "single"
    if resolved == "local":
        return resolved
    raise ValueError("不支援的分析策略")


def normalize_reasoning_effort(value: Any) -> str:
    resolved = str(value or "none").strip().casefold()
    if resolved not in REASONING_EFFORTS:
        raise ValueError(f"reasoning_effort 只允許：{'、'.join(REASONING_EFFORTS)}")
    return resolved


def canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def stored_analysis_fingerprint(plan: Mapping[str, Any]) -> str:
    """Match the existing synchronous result identity when selecting work."""
    identity = dict(plan)
    identity.pop("caption_display_controls", None)
    identity.pop("repair_policy", None)
    return fingerprint(identity)


def reusable_analysis_fingerprint(plan: Mapping[str, Any]) -> str:
    """Compare semantic plans without local ranking/version metadata.

    Prompt/rubric, provider, model, captions, safety and pixel inputs remain
    part of the identity. This does not replace a frozen Batch request hash.
    """
    identity = dict(plan)
    for field in (
        "caption_display_controls", "repair_policy", "ranking_weights",
        "favorite_bonus", "favorite_override", "scoring_profile_id",
    ):
        identity.pop(field, None)
    return fingerprint(identity)


def provider_prompt_contract_sha256(
    *,
    prompt_version: str,
    scoring_rules_sha256: str,
    schema_version: int,
    schema_kind: str,
    caption_generation_controls: Mapping[str, Any] | None,
    reasoning_effort: str,
    provider_behavior_revision: str,
) -> str:
    """Hash only behavior that can change the provider's Vision JSON contract."""

    return fingerprint(
        {
            "provider_prompt_contract_version": PROVIDER_PROMPT_CONTRACT_VERSION,
            "prompt_version": str(prompt_version),
            "scoring_rules_sha256": str(scoring_rules_sha256),
            "schema_version": int(schema_version),
            "schema_kind": str(schema_kind),
            "caption_generation_controls": dict(caption_generation_controls or {}),
            "reasoning_effort": normalize_reasoning_effort(reasoning_effort),
            "provider_behavior_revision": str(provider_behavior_revision),
        }
    )


def build_analysis_plan(
    *,
    strategy: str,
    provider_route: Sequence[Mapping[str, Any]],
    low_model: str,
    high_model: str,
    stage_two_threshold: float,
    scoring_profile_id: str,
    caption_controls: Mapping[str, Any] | None,
    prompt_version: str,
    high_image_max_side: int,
    caption_display_controls: Mapping[str, Any] | None = None,
    prefilter: Mapping[str, Any] | None = None,
    execution_policy: Mapping[str, Any] | None = None,
    scoring_rules: str = "",
    reasoning_effort: str = "none",
    repair_policy: Mapping[str, Any] | None = None,
    provider_behavior_revision: str = "",
) -> dict[str, Any]:
    """Return a complete immutable single-image plan.

    The legacy low/high arguments remain in the function signature so callers
    that still construct a plan can be upgraded without a flag day.  New
    frozen plans contain only the canonical single-call fields; historical
    frozen plans are upgraded by :func:`normalize_analysis_plan`.
    """
    normalized_strategy = normalize_analysis_strategy(strategy)
    high_side = int(high_image_max_side)
    if high_side not in {512, 1024, 1600}:
        high_side = 1024
    route = []
    for item in provider_route:
        route_item = {
            "provider_id": str(item.get("provider_id") or item.get("id") or ""),
            "display_name": str(item.get("display_name") or item.get("name") or ""),
            "priority": int(item.get("priority", 100)),
            "config_revision": str(item.get("config_revision") or item.get("updated_at") or ""),
        }
        if item.get("usage_scope") == "backfill":
            route_item["usage_scope"] = "backfill"
        if item.get("complementary_lane") in {"openai_backfill", "openrouter_daily"}:
            route_item["complementary_lane"] = str(item["complementary_lane"])
        configured_model = str(item.get("model") or "").strip()
        # Keep the historical plan shape/fingerprint unchanged when a
        # Provider intentionally uses the global model fallback.
        if configured_model:
            route_item["model"] = configured_model
        route.append(route_item)
    rules_sha256 = hashlib.sha256(str(scoring_rules).encode("utf-8")).hexdigest()
    high_input = {
        "detail": "high",
        "max_side": high_side,
        "jpeg_quality": AI_IMAGE_JPEG_QUALITY,
        "exif_transpose": True,
        "preprocessing_version": VISION_INPUT_VERSION,
    }
    configured_repair = dict(repair_policy or {})
    repair_model = str(configured_repair.get("model") or high_model).strip()
    try:
        configured_repair_tokens = int(configured_repair.get("max_tokens", REPAIR_TOKEN_CAP))
    except (TypeError, ValueError):
        configured_repair_tokens = REPAIR_TOKEN_CAP
    repair_max_tokens = max(256, min(REPAIR_TOKEN_CAP, configured_repair_tokens))
    schema_kind = "basic" if normalized_strategy == "local" else "full"
    normalized_effort = normalize_reasoning_effort(reasoning_effort)
    behavior_revision = str(provider_behavior_revision or (route[0]["config_revision"] if route else ""))
    contract_sha256 = provider_prompt_contract_sha256(
        prompt_version=str(prompt_version),
        scoring_rules_sha256=rules_sha256,
        schema_version=SCHEMA_VERSION,
        schema_kind=schema_kind,
        caption_generation_controls=caption_controls,
        reasoning_effort=normalized_effort,
        provider_behavior_revision=behavior_revision,
    )
    return {
        "strategy": normalized_strategy,
        "model": str(high_model),
        "provider_route": route,
        "scoring_profile_id": str(scoring_profile_id),
        "scoring_rules_sha256": rules_sha256,
        "scoring_rules": str(scoring_rules),
        "provider_behavior_revision": behavior_revision,
        "provider_prompt_contract_version": PROVIDER_PROMPT_CONTRACT_VERSION,
        "provider_prompt_contract_sha256": contract_sha256,
        "caption_controls": dict(caption_controls or {}),
        "caption_display_controls": dict(caption_display_controls or {}),
        "prompt_version": str(prompt_version),
        "schema_version": SCHEMA_VERSION,
        "schema_kind": schema_kind,
        "analysis_call_policy": {
            "max_image_calls_per_photo": 1,
            "repair_calls_are_text_only": True,
            "legacy_two_stage_replay": False,
        },
        "vision_input": high_input,
        "prefilter": dict(prefilter or {}),
        "ai_execution_policy": dict(execution_policy or {}),
        "reasoning_effort": normalized_effort,
        "repair_policy": {
            "enabled": False,
            "model": repair_model,
            "max_tokens": repair_max_tokens,
            "max_attempts": 1,
            "text_only": True,
        },
    }


def normalize_analysis_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Upgrade a frozen legacy plan to the canonical one-image shape."""
    raw = dict(plan)
    # Ranking is server-owned and fixed. Historical plans may contain these
    # inert fields, but execution and new frozen plans must not carry them.
    raw.pop("ranking_weights", None)
    raw.pop("favorite_bonus", None)
    raw.pop("favorite_override", None)
    strategy = normalize_analysis_strategy(raw.get("strategy", "single"))
    if "model" not in raw:
        raw["model"] = str(raw.get("high_model") or raw.get("low_model") or "")
    if not str(raw.get("model") or "").strip() and strategy != "local":
        raise ValueError("分析計畫缺少 model")
    if "vision_input" not in raw:
        raw["vision_input"] = dict(
            raw.get("high_vision_input")
            or raw.get("low_vision_input")
            or {
                "detail": "high",
                "max_side": 1024,
                "jpeg_quality": AI_IMAGE_JPEG_QUALITY,
                "exif_transpose": True,
                "preprocessing_version": VISION_INPUT_VERSION,
            }
        )
    vision = dict(raw["vision_input"])
    max_side = int(vision.get("max_side", 1024))
    if max_side not in {512, 1024, 1600}:
        max_side = 1024
    vision.update(
        detail=str(vision.get("detail", "high")),
        max_side=max_side,
        jpeg_quality=int(vision.get("jpeg_quality", AI_IMAGE_JPEG_QUALITY)),
        exif_transpose=bool(vision.get("exif_transpose", True)),
        # Pixel generation is owned by the running decoder, not a user/model
        # setting. Upgrade the execution copy so an old frozen plan cannot
        # label a newly generated v2 derivative as historical Vision pixels.
        preprocessing_version=VISION_INPUT_VERSION,
    )
    raw["vision_input"] = vision
    raw_controls = dict(raw.get("caption_controls") or {})
    display_controls = dict(raw.get("caption_display_controls") or {})
    if "copy_default_style" in raw_controls:
        display_controls.setdefault("copy_default_style", raw_controls["copy_default_style"])
    raw["caption_controls"] = raw_controls
    raw["caption_display_controls"] = display_controls
    raw["strategy"] = strategy
    raw["schema_kind"] = "basic" if strategy == "local" else "full"
    # A previously frozen v5 request must keep its v5 response contract.  An
    # old plan without an explicit schema_version also predates v6.
    frozen_schema_version = int(raw.get("schema_version") or 5)
    if frozen_schema_version not in {5, SCHEMA_VERSION}:
        raise ValueError("分析計畫的 Schema 版本不支援")
    raw["schema_version"] = frozen_schema_version
    has_scoring_contract = "scoring_rules" in raw or "scoring_rules_sha256" in raw
    if has_scoring_contract:
        scoring_rules = str(raw.get("scoring_rules", ""))
        raw["scoring_rules_sha256"] = str(
            raw.get("scoring_rules_sha256") or hashlib.sha256(scoring_rules.encode("utf-8")).hexdigest()
        )
        route = list(raw.get("provider_route") or [])
        raw["provider_behavior_revision"] = str(
            raw.get("provider_behavior_revision")
            or (route[0].get("config_revision") if route and isinstance(route[0], Mapping) else "")
            or ""
        )
        raw["provider_prompt_contract_version"] = PROVIDER_PROMPT_CONTRACT_VERSION
        raw["provider_prompt_contract_sha256"] = provider_prompt_contract_sha256(
            prompt_version=str(raw.get("prompt_version", "")),
            scoring_rules_sha256=raw["scoring_rules_sha256"],
            schema_version=int(raw["schema_version"]),
            schema_kind=str(raw["schema_kind"]),
            caption_generation_controls=raw_controls,
            reasoning_effort=normalize_reasoning_effort(raw.get("reasoning_effort", "none")),
            provider_behavior_revision=raw["provider_behavior_revision"],
        )
    policy = dict(raw.get("analysis_call_policy") or {})
    policy.update(max_image_calls_per_photo=1, repair_calls_are_text_only=True, legacy_two_stage_replay=False)
    raw["analysis_call_policy"] = policy
    configured_repair = dict(raw.get("repair_policy") or {})
    legacy_repair_model = str(
        configured_repair.get("model")
        or raw.get("repair_model")
        or raw.get("model")
        or raw.get("high_model")
        or raw.get("low_model")
        or ""
    ).strip()
    try:
        configured_repair_tokens = int(configured_repair.get("max_tokens", REPAIR_TOKEN_CAP))
    except (TypeError, ValueError):
        configured_repair_tokens = REPAIR_TOKEN_CAP
    raw["repair_policy"] = {
        "enabled": bool(configured_repair.get("enabled", True)),
        "model": legacy_repair_model,
        "max_tokens": max(256, min(REPAIR_TOKEN_CAP, configured_repair_tokens)),
        "max_attempts": 1,
        "text_only": True,
    }
    return raw



def effective_provider_contract(plan: Mapping[str, Any], provider_id: str, model: str) -> str | None:
    """Compare frozen semantics for the actual provider, independently of route order."""
    route = plan.get("provider_route")
    if not isinstance(route, list):
        return None
    selected = next((item for item in route if isinstance(item, dict)
                     and str(item.get("provider_id") or item.get("id") or "") == provider_id), None)
    if selected is None or not selected.get("config_revision"):
        return None
    actual_model = str(selected.get("model") or plan.get("model") or plan.get("high_model") or "")
    if actual_model != model:
        return None
    rules_digest = plan.get("scoring_rules_sha256")
    if not rules_digest and plan.get("scoring_rules"):
        rules_digest = hashlib.sha256(str(plan["scoring_rules"]).encode("utf-8")).hexdigest()
    return fingerprint({
        "provider_id": provider_id, "revision": selected["config_revision"], "model": model,
        "prompt_version": plan.get("prompt_version"), "schema_version": plan.get("schema_version"),
        "schema_kind": plan.get("schema_kind"), "scoring_rules_sha256": rules_digest,
        "caption_controls": plan.get("caption_controls") or {},
        "reasoning_effort": plan.get("reasoning_effort"),
        "vision_input": plan.get("vision_input") or plan.get("high_vision_input") or {},
        "provider_prompt_contract_version": plan.get("provider_prompt_contract_version"),
    })
