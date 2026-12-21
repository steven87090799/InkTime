"""Bounded Provider capability contracts using only synthetic image data."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
import tempfile
from typing import Any
from uuid import uuid4

from PIL import Image, ImageDraw

from inktime.app.core.ai_trace_payloads import bounded_text
from inktime.app.domain.analysis.plan import repair_output_token_cap
from inktime.app.domain.analysis.json_repair import (
    assert_semantic_repair_integrity,
    repair_source_object,
    semantic_repair_snapshot,
)
from inktime.app.domain.analysis.schema import analysis_json_decoder, AnalysisValidationError, validate_model_response
from inktime.app.providers.base import request_definitely_not_sent, ProviderResponse, VisionAttemptState, IncompleteProviderResponse, assert_complete_response


CONTRACT_LEVELS = (1, 2, 3)
LEVEL2_STAGE = "provider_contract_level2"


SHAPE_NAMES = ("rectangle", "circle", "triangle")


def _synthetic_contract_image(path: Path, shapes=None) -> Path:
    """The answer stays in the test runner; labels never enter the image."""
    shapes = SHAPE_NAMES[:2] if shapes is None else tuple(shapes)
    image = Image.new("RGB", (256, 256), "white")
    draw = ImageDraw.Draw(image)
    for index, shape in enumerate(shapes):
        x = 12 + index * 80
        box = (x, 60, x + 64, 150)
        color = ((220, 40, 40), (30, 80, 220), (30, 160, 60))[index]
        if shape == "rectangle":
            draw.rectangle(box, fill=color)
        elif shape == "circle":
            draw.ellipse((x, 60, x + 64, 124), fill=color)
        elif shape == "triangle":
            draw.polygon(((x + 32, 60), (x, 150), (x + 64, 150)), fill=color)
        else:
            raise ValueError("unsupported challenge shape")
    image.save(path, format="PNG", optimize=False)
    return path


def _usage_snapshot(provider: Any, model: str, response: ProviderResponse) -> dict[str, Any]:
    usage = response.usage
    reported = usage.provider_reported_cost
    served = str(response.served_model or model)
    estimated = provider.estimate_cost(served, usage) if usage.tokens_reported else None
    if reported is not None:
        source = "provider_reported"
    elif estimated is not None:
        source = "estimated"
    else:
        source = "unknown"
    return {
        "model": served, "tokens_reported": usage.tokens_reported,
        "usage_status": "pass" if usage.tokens_reported else "partial" if reported is not None else "missing",
        "input_tokens": max(0, int(usage.input_tokens)),
        "output_tokens": max(0, int(usage.output_tokens)),
        "cached_tokens": max(0, int(usage.cached_tokens)),
        "reasoning_tokens": max(0, int(usage.reasoning_tokens)),
        "cost_source": source,
        "provider_reported_cost": reported,
        "estimated_cost": estimated,
        "unknown_cost_count": int(source == "unknown"),
    }


def _privacy_policy_snapshot(provider: Any) -> dict[str, Any]:
    if str(getattr(provider, "kind", "")).casefold() != "openrouter":
        return {
            "data_collection": "not_applicable",
            "zdr": False,
            "configured": False,
        }
    options = getattr(provider, "options", {})
    options = options if isinstance(options, dict) else {}
    data_collection = options.get("data_collection")
    if data_collection not in {"allow", "deny"}:
        data_collection = "openrouter_default"
    zdr_explicit = type(options.get("zdr")) is bool
    zdr = bool(options.get("zdr")) if zdr_explicit else False
    return {
        "data_collection": data_collection,
        "zdr": zdr,
        "configured": data_collection == "deny" and zdr_explicit and zdr,
    }


def _provider_error_snapshot(exc: Exception) -> dict[str, Any] | None:
    """Expose only bounded, redacted fields that are useful to an administrator."""

    response_info = getattr(exc, "response_info", {})
    response_info = response_info if isinstance(response_info, dict) else {}
    values = {
        "error_code": getattr(exc, "code", None),
        "http_status": getattr(exc, "http_status", None),
        "provider_error_code": (
            getattr(exc, "provider_error_code", None) or response_info.get("provider_error_code")
        ),
        "provider_error_message": response_info.get("provider_error_message"),
        "request_id": getattr(exc, "request_id", None) or response_info.get("request_id"),
    }
    result: dict[str, Any] = {}
    for key, value in values.items():
        if value is None or value == "":
            continue
        if key == "http_status":
            try:
                result[key] = int(value)
            except (TypeError, ValueError):
                continue
        else:
            result[key] = bounded_text(
                value,
                maximum_bytes=500 if key == "provider_error_message" else 128,
            )
    return result or None


def _provider_failure_message(prefix: str, exc: Exception) -> tuple[str, dict[str, Any] | None]:
    snapshot = _provider_error_snapshot(exc)
    if snapshot is None:
        return f"{prefix}: {exc.__class__.__name__}", None
    details = []
    if snapshot.get("error_code"):
        details.append(str(snapshot["error_code"]))
    if snapshot.get("http_status"):
        details.append(f"HTTP {snapshot['http_status']}")
    if snapshot.get("provider_error_code"):
        details.append(str(snapshot["provider_error_code"]))
    if snapshot.get("provider_error_message"):
        details.append(str(snapshot["provider_error_message"]))
    return f"{prefix}: {' / '.join(details) or exc.__class__.__name__}", snapshot


def _checks(provider: Any, *, level: int, ok: bool, schema_valid: bool | None, usage: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "connectivity": "pass" if (level == 1 and ok) or level >= 2 and usage is not None else "fail",
        "vision": "not_run" if level == 1 else "not_verified" if level == 3 else "pass" if ok and schema_valid else "fail",
        "visual_accuracy": "not_run" if level == 1 else "not_verified" if level == 3 else "pass" if ok else "fail",
        "json_schema": "not_run" if level < 2 else "pass" if schema_valid else "fail",
        "usage": "not_run" if usage is None else usage["usage_status"],
        "model_list_membership": "not_verified",
        "cost_source": usage.get("cost_source") if usage is not None else None,
        "privacy_policy": _privacy_policy_snapshot(provider),
    }


def _safe_failure(
    provider: Any,
    level: int,
    message: str,
    *,
    vision_requests: int = 0,
    repair_requests: int = 0,
    repair_attempts: int = 0,
    repair_responses: int = 0,
    network_request_attempts: int = 0,
    network_responses: int = 0,
    vision_started: bool = False,
    vision_completed: bool = False,
    repair_attempted: bool = False,
    repair_completed: bool = False,
    usage: dict[str, Any] | None = None,
    provider_error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "level": level,
        "ok": False,
        "message": message,
        "vision_requests": vision_requests,
        "repair_requests": repair_requests,
        "local_vision_attempts": int(level >= 2),
        "repair_attempts": repair_attempts,
        "repair_responses": repair_responses,
        "network_request_attempts": network_request_attempts,
        "network_responses": network_responses,
        "network_requests": network_request_attempts,
        "request_counting_policy": "conservative_attempted_calls",
        "vision_started": vision_started,
        "vision_completed": vision_completed,
        "repair_attempted": repair_attempted,
        "repair_completed": repair_completed,
        "schema_valid": False,
        "usage": usage,
    }
    if provider_error is not None:
        result["provider_error"] = provider_error
    result["checks"] = _checks(provider, level=level, ok=False, schema_valid=False, usage=usage)
    return result


def _level2_answer(content: str) -> dict | None:
    try:
        value = analysis_json_decoder().decode(content)
    except (TypeError, ValueError, RecursionError, AnalysisValidationError):
        return None
    shapes = value.get("detected_shapes") if isinstance(value, dict) else None
    if (isinstance(value, dict) and set(value) == {"vision_ok", "detected_shapes"}
            and type(value["vision_ok"]) is bool and isinstance(shapes, list)
            and len(shapes) <= 3 and all(isinstance(shape, str) and shape in SHAPE_NAMES for shape in shapes)
            and len(set(shapes)) == len(shapes)):
        return value
    return None


def _valid_level2_response(content: str, expected_shapes=("rectangle", "circle")) -> bool:
    answer = _level2_answer(content)
    return bool(answer and answer["vision_ok"] and set(answer["detected_shapes"]) == set(expected_shapes))


def run_provider_contract(provider: Any, *, level: int, model: str, budgets=None) -> dict[str, Any]:
    """Run one explicitly selected contract without touching production photos.

    Level 1 performs only the bounded `/models` connection check.  Level 2
    sends one randomized 256px synthetic image with a small output cap and
    never repairs.  Level 3 sends one synthetic image using the full schema and
    permits at most one text-only repair when validation fails.
    """

    def paid_call(method, **kwargs):
        return budgets.call(provider, method, **kwargs) if budgets is not None else getattr(provider, method)(**kwargs)

    if level not in CONTRACT_LEVELS:
        raise ValueError("Provider contract level 只允許 1、2 或 3")
    if level == 1:
        try:
            valid, _ = provider.validate_config()
        except Exception as exc:
            message, provider_error = _provider_failure_message("Level 1 connection failed", exc)
            return _safe_failure(
                provider,
                level,
                message,
                network_request_attempts=1,
                network_responses=0,
                provider_error=provider_error,
            )
        result: dict[str, Any] = {
            "level": level,
            "ok": bool(valid),
            "message": "Level 1 connection passed. Model availability, image understanding and output format were not tested." if valid else "Level 1 connection failed",
            "vision_requests": 0,
            "repair_requests": 0,
            "repair_attempts": 0,
            "repair_responses": 0,
            "network_request_attempts": 1,
            "network_responses": 1 if valid else 0,
            "network_requests": 1,
            "request_counting_policy": "conservative_attempted_calls",
            "vision_started": False,
            "vision_completed": False,
            "repair_attempted": False,
            "repair_completed": False,
            "schema_valid": None,
            "usage": None,
        }
        result["checks"] = _checks(provider, level=level, ok=bool(valid), schema_valid=None, usage=None)
        # Responses validates a parsed model list. A negative membership
        # result still proves that the account endpoint answered.
        from inktime.app.providers.openai_responses import OpenAIResponsesProvider

        if isinstance(provider, OpenAIResponsesProvider) and provider.api_key:
            result["checks"]["connectivity"] = "pass"
            result["network_responses"] = 1
            if getattr(provider, "configured_model", ""):
                result["checks"]["model_list_membership"] = "pass" if valid else "fail"
            if not valid:
                result["message"] = "Level 1 connection passed. No matching model in the account list. No image request was sent."
        return result

    vision_requests = 0
    repair_requests = 0
    repair_attempts = 0
    repair_responses = 0
    network_request_attempts = 0
    network_responses = 0
    vision_started = False
    vision_completed = False
    repair_attempted = False
    repair_completed = False
    provider_request_context_id = f"provider-contract|{uuid4()}"
    with tempfile.TemporaryDirectory(prefix="inktime-provider-contract-") as directory:
        expected_shapes = tuple(secrets.SystemRandom().sample(SHAPE_NAMES, secrets.randbelow(3) + 1))
        image_path = _synthetic_contract_image(Path(directory) / "inktime-test.png", expected_shapes)
        vision_requests = 1
        network_request_attempts = 1
        vision_started = True
        attempt = VisionAttemptState()
        try:
            response = paid_call("analyze",
                image_path=image_path,
                model=model,
                detail="high",
                stage=LEVEL2_STAGE if level == 2 else "single",
                max_tokens=256 if level == 2 else 2048,
                reasoning_effort="none",
                vision_attempt=attempt,
                provider_request_context_id=provider_request_context_id,
            )
            network_responses = 1
            vision_completed = True
        except Exception as exc:
            if not attempt.vision_started and (request_definitely_not_sent(exc) or
                                                str(getattr(exc, "code", "")).startswith("BUDGET-")):
                network_request_attempts = vision_requests = 0
                vision_started = False
            message, provider_error = _provider_failure_message(
                f"Level {level} synthetic Vision failed", exc
            )
            return _safe_failure(
                provider,
                level,
                message,
                vision_requests=vision_requests,
                network_request_attempts=network_request_attempts,
                network_responses=network_responses,
                vision_started=vision_started,
                vision_completed=vision_completed,
                provider_error=provider_error,
            )

        usage = _usage_snapshot(provider, model, response)
        try:
            assert_complete_response(response)
        except IncompleteProviderResponse as exc:
            return _safe_failure(
                provider, level, str(exc), usage=usage,
                vision_requests=vision_requests,
                network_request_attempts=network_request_attempts,
                network_responses=network_responses,
                vision_started=vision_started, vision_completed=vision_completed,
                provider_error={"error_code": exc.code},
            )
        schema_valid = False
        if level == 2:
            answer = _level2_answer(response.content)
            schema_valid = answer is not None
            if not answer or not answer["vision_ok"] or set(answer["detected_shapes"]) != set(expected_shapes):
                result = {
                    "level": level,
                    "ok": False,
                    "message": "Level 2 response did not satisfy the synthetic shape contract; no repair was attempted",
                    "vision_requests": vision_requests,
                    "repair_requests": repair_requests,
                    "repair_attempts": repair_attempts,
                    "repair_responses": repair_responses,
                    "network_request_attempts": network_request_attempts,
                    "network_responses": network_responses,
                    "network_requests": network_request_attempts,
                    "request_counting_policy": "conservative_attempted_calls",
                    "vision_started": vision_started,
                    "vision_completed": vision_completed,
                    "repair_attempted": repair_attempted,
                    "repair_completed": repair_completed,
                    "schema_valid": schema_valid,
                    "usage": usage,
                }
                result["checks"] = _checks(
                    provider, level=level, ok=False, schema_valid=schema_valid, usage=usage
                )
                return result
        else:
            try:
                validate_model_response(response.content, caption_controls=getattr(provider, "caption_controls", None))
                schema_valid = True
            except AnalysisValidationError:
                pass
        if not schema_valid and level == 3:
            try:
                repair_source = repair_source_object(response.content)
                semantic_snapshot = semantic_repair_snapshot(repair_source)
            except AnalysisValidationError:
                semantic_snapshot = None
            if semantic_snapshot is None:
                result = {
                    "level": level,
                    "ok": False,
                    "message": "Level 3 response lacked immutable semantics; a new Vision analysis is required",
                    "vision_requests": vision_requests,
                    "repair_requests": 0,
                    "repair_attempts": 0,
                    "repair_responses": 0,
                    "network_request_attempts": network_request_attempts,
                    "network_responses": network_responses,
                    "network_requests": network_request_attempts,
                    "request_counting_policy": "conservative_attempted_calls",
                    "vision_started": vision_started,
                    "vision_completed": vision_completed,
                    "repair_attempted": False,
                    "repair_completed": False,
                    "schema_valid": False,
                    "usage": usage,
                }
                result["checks"] = _checks(
                    provider, level=level, ok=False, schema_valid=False, usage=usage
                )
                return result
            repair_attempts = 1
            repair_requests = 1
            repair_attempted = True
            network_request_attempts += 1
            try:
                repaired = paid_call("repair_json",
                    invalid_content=json.dumps(repair_source, ensure_ascii=False),
                    validation_error="synthetic contract schema validation failed",
                    immutable_semantic_values=semantic_snapshot,
                    model=model,
                    max_tokens=repair_output_token_cap(getattr(budgets, "settings", None)),
                    stage="single",
                    provider_request_context_id=provider_request_context_id,
                )
                repair_responses = 1
                repair_completed = True
                network_responses += 1
                repair_usage = _usage_snapshot(provider, model, repaired)
                # Preserve the fact that a repair happened while exposing only
                # bounded usage fields, never raw provider response content.
                for key in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"):
                    usage[key] += repair_usage[key]
                if usage["usage_status"] != repair_usage["usage_status"]:
                    usage["usage_status"] = "partial"
                usage["tokens_reported"] &= repair_usage["tokens_reported"]
                usage["unknown_cost_count"] += repair_usage["unknown_cost_count"]
                if repair_usage["provider_reported_cost"] is not None:
                    usage["provider_reported_cost"] = (
                        float(usage["provider_reported_cost"] or 0)
                        + float(repair_usage["provider_reported_cost"])
                    )
                if repair_usage["estimated_cost"] is not None:
                    usage["estimated_cost"] = float(usage["estimated_cost"] or 0) + float(
                        repair_usage["estimated_cost"]
                    )
                usage["cost_source"] = (
                    "unknown"
                    if usage["unknown_cost_count"]
                    else "provider_reported"
                    if usage["provider_reported_cost"] is not None
                    else "estimated"
                    if usage["estimated_cost"] is not None
                    else "unknown"
                )
                assert_complete_response(repaired)
                repaired_value = validate_model_response(
                    repaired.content, caption_controls=getattr(provider, "caption_controls", None)
                )
                assert_semantic_repair_integrity(semantic_snapshot, repaired_value)
                schema_valid = True
            except (AnalysisValidationError, IncompleteProviderResponse):
                schema_valid = False
            except Exception as exc:
                budget_blocked = str(getattr(exc, "code", "")).startswith("BUDGET-")
                if budget_blocked:
                    repair_requests = repair_attempts = 0
                    repair_attempted = False
                    network_request_attempts -= 1
                if usage is not None and not budget_blocked:
                    usage["unknown_cost_count"] += 1
                    usage["cost_source"] = "unknown"
                message, provider_error = _provider_failure_message(
                    "Level 3 text-only repair failed", exc
                )
                return _safe_failure(
                    provider,
                    level,
                    message,
                    vision_requests=vision_requests,
                    repair_requests=repair_requests,
                    repair_attempts=repair_attempts,
                    repair_responses=repair_responses,
                    network_request_attempts=network_request_attempts,
                    network_responses=network_responses,
                    vision_started=vision_started,
                    vision_completed=vision_completed,
                    repair_attempted=repair_attempted,
                    repair_completed=repair_completed,
                    usage=usage,
                    provider_error=provider_error,
                )

        result = {
            "level": level,
            "production_acceptance": False,
            "contract_scope": "synthetic_diagnostic_with_optional_paid_repair",
            "ok": schema_valid,
            "message": f"Level {level} synthetic contract {'passed' if schema_valid else 'failed'}",
            "vision_requests": vision_requests,
            "repair_requests": repair_requests,
            "repair_attempts": repair_attempts,
            "repair_responses": repair_responses,
            "network_request_attempts": network_request_attempts,
            "network_responses": network_responses,
            "network_requests": network_request_attempts,
            "request_counting_policy": "conservative_attempted_calls",
            "vision_started": vision_started,
            "vision_completed": vision_completed,
            "repair_attempted": repair_attempted,
            "repair_completed": repair_completed,
            "schema_valid": schema_valid,
            "usage": usage,
        }
        result["checks"] = _checks(
            provider, level=level, ok=schema_valid, schema_valid=schema_valid, usage=usage
        )
        return result
