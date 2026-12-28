from __future__ import annotations

import json
import unicodedata
import math
from copy import deepcopy
from typing import Any

from inktime.app.domain.analysis.traditional_chinese import to_taiwan_traditional

SCHEMA_VERSION = 6
PREVIOUS_SCHEMA_VERSION = 5
LEGACY_SCHEMA_VERSION = 4
SUPPORTED_ANALYSIS_SCHEMA_VERSIONS = frozenset({LEGACY_SCHEMA_VERSION, PREVIOUS_SCHEMA_VERSION, SCHEMA_VERSION})
CAPTION_MAX_CHARS = 100
SIDE_CAPTION_MIN_CHARS = 1
SIDE_CAPTION_MAX_CHARS = 20
VISIBLE_DETAIL_MAX_CHARS = 40
# New work defaults to 16; stored v6 results and frozen 20-char plans stay valid.
DEFAULT_SIDE_CAPTION_MAX_CHARS = 16
LEGACY_SIDE_CAPTION_MIN_CHARS = 8
LEGACY_SIDE_CAPTION_MAX_CHARS = 16
CAPTION_VARIANT_STYLES = ("natural", "warm", "literary", "humorous", "minimal")
ALLOWED_TYPES = {
    "人物",
    "孩子",
    "家庭",
    "旅行",
    "風景",
    "美食",
    "寵物",
    "貓咪",
    "日常",
    "活動",
    "建築",
    "夜景",
    "植物",
    "文件",
    "收據",
    "截圖",
    "雜物",
    "其他",
}
SPECIAL_CODES = {
    "group_photo",
    "meaningful_activity",
    "major_event",
    "rare_moment",
    "milestone",
    "travel_memory",
    "family_moment",
    "strong_interaction",
    "ceremony",
    "performance",
}
CONTENT_FILTER_CODES = {
    "sexualized_content",
    "explicit_nudity",
    "female_glamour_portrait",
}
DISPLAY_EXCLUSION_CATEGORIES = {
    "none",
    "adult_media_cover",
    "commercial_model_photo",
    "screenshot",
    "document_record",
}
ORIENTATION_EVIDENCE = {
    "faces_upright",
    "text_upright",
    "horizon_level",
    "gravity_objects",
    "architecture_vertical",
    "insufficient_visual_cues",
}
POSITIONS = [
    "center",
    "left",
    "right",
    "top",
    "bottom",
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "unknown",
]
# Every enum member the wire schema can carry.  These are protocol identifiers,
# not prose, so Traditional-Chinese conversion must leave them untouched: s2twp
# rewrites 文件 -> 檔案, which then fails its own enum check and terminally
# rejects (after billing) any photo the model classified as a document.
PROTOCOL_ENUM_VALUES = frozenset(
    set(ALLOWED_TYPES)
    | set(SPECIAL_CODES)
    | set(CONTENT_FILTER_CODES)
    | set(DISPLAY_EXCLUSION_CATEGORIES)
    | set(ORIENTATION_EVIDENCE)
    | set(POSITIONS)
    | {"none"}
)


def _object(properties: dict) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": sorted(properties),
        "properties": properties,
    }


def _enum_array(values, minimum=0, maximum=5) -> dict:
    return {
        "type": "array",
        "items": {"type": "string", "enum": sorted(values)},
        "minItems": minimum,
        "maxItems": maximum,
        "uniqueItems": True,
    }


LEGACY_V4_JSON_SCHEMA: dict[str, Any] = {
    "name": "inktime_photo_analysis",
    "strict": True,
    "schema": _object(
        {
            "schema_version": {"type": "integer", "const": LEGACY_SCHEMA_VERSION},
            "types": _enum_array(ALLOWED_TYPES, 1, 3),
            "memory_score": {"type": "number", "minimum": 0, "maximum": 100},
            "visual_score": {"type": "number", "minimum": 0, "maximum": 100},
            "special_level": {"type": "integer", "minimum": 0, "maximum": 4},
            "special_codes": _enum_array(SPECIAL_CODES, 0, 2),
            "people_count": {"type": "integer", "minimum": 0, "maximum": 10000},
            "caption": {"type": "string", "minLength": 10, "maxLength": CAPTION_MAX_CHARS},
            "side_caption": {
                "type": "string",
                "minLength": LEGACY_SIDE_CAPTION_MIN_CHARS,
                "maxLength": LEGACY_SIDE_CAPTION_MAX_CHARS,
            },
            "content_filter": _object(
                {
                    code: _object({
                        "detected": {"type": "boolean"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    })
                    for code in sorted(CONTENT_FILTER_CODES)
                }
            ),
            "subject_position": {"type": "string", "enum": POSITIONS},
            "text_safe_area": {"type": "string", "enum": [*POSITIONS, "none"]},
            "visual_orientation": _object(
                {
                    "rotation_cw": {
                        "anyOf": [{"type": "integer", "enum": [0, 90, 180, 270]}, {"type": "null"}]
                    },
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "ambiguous": {"type": "boolean"},
                    "evidence": _enum_array(ORIENTATION_EVIDENCE, 1, 6),
                }
            ),
        }
    ),
}


V5_ANALYSIS_JSON_SCHEMA: dict[str, Any] = {
    "name": "inktime_photo_analysis",
    "strict": True,
    "schema": _object(
        {
            "schema_version": {"type": "integer", "const": PREVIOUS_SCHEMA_VERSION},
            "types": _enum_array(ALLOWED_TYPES, 1, 3),
            "memory_score": {"type": "number", "minimum": 0, "maximum": 100},
            "visual_score": {"type": "number", "minimum": 0, "maximum": 100},
            "special_level": {"type": "integer", "minimum": 0, "maximum": 4},
            "side_caption": {
                "type": "string",
                "minLength": LEGACY_SIDE_CAPTION_MIN_CHARS,
                "maxLength": LEGACY_SIDE_CAPTION_MAX_CHARS,
            },
            "content_filter": _object(
                {
                    code: _object({
                        "detected": {"type": "boolean"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    })
                    for code in sorted(CONTENT_FILTER_CODES)
                }
            ),
            "visual_orientation": _object(
                {
                    "rotation_cw": {
                        "anyOf": [{"type": "integer", "enum": [0, 90, 180, 270]}, {"type": "null"}]
                    },
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "ambiguous": {"type": "boolean"},
                    "evidence": _enum_array(ORIENTATION_EVIDENCE, 1, 6),
                }
            ),
        }
    ),
}
ANALYSIS_JSON_SCHEMA: dict[str, Any] = deepcopy(V5_ANALYSIS_JSON_SCHEMA)
ANALYSIS_JSON_SCHEMA["schema"]["properties"]["schema_version"]["const"] = SCHEMA_VERSION
ANALYSIS_JSON_SCHEMA["schema"]["properties"]["side_caption"].update(
    minLength=SIDE_CAPTION_MIN_CHARS, maxLength=SIDE_CAPTION_MAX_CHARS,
)
ANALYSIS_JSON_SCHEMA["schema"]["properties"]["display_exclusion"] = _object(
    {
        "category": {"type": "string", "enum": sorted(DISPLAY_EXCLUSION_CATEGORIES)},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    }
)
ANALYSIS_JSON_SCHEMA["schema"]["required"] = sorted(ANALYSIS_JSON_SCHEMA["schema"]["properties"])
FULL_ANALYSIS_JSON_SCHEMA = ANALYSIS_JSON_SCHEMA
REQUIRED_FIELDS = set(ANALYSIS_JSON_SCHEMA["schema"]["required"])
OBSERVATION_ANALYSIS_JSON_SCHEMA = deepcopy(ANALYSIS_JSON_SCHEMA)
OBSERVATION_ANALYSIS_JSON_SCHEMA["schema"]["properties"]["visible_detail"] = {
    "type": "string", "minLength": 0, "maxLength": VISIBLE_DETAIL_MAX_CHARS,
}
OBSERVATION_ANALYSIS_JSON_SCHEMA["schema"]["required"] = sorted(OBSERVATION_ANALYSIS_JSON_SCHEMA["schema"]["properties"])


PROVIDER_CONTRACT_JSON_SCHEMA: dict[str, Any] = {
    "name": "inktime_provider_vision_contract",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["vision_ok", "detected_shapes"],
        "properties": {
            "vision_ok": {"type": "boolean"},
            "detected_shapes": {
                "type": "array",
                "items": {"type": "string", "enum": ["rectangle", "circle", "triangle"]},
                "minItems": 0,
                "maxItems": 3,
                "uniqueItems": True,
            },
        },
    },
}


def normalize_caption_controls(controls: dict[str, Any]) -> dict[str, Any]:
    """Bound current side-caption settings to one nonempty sentence, at most 20 chars."""
    normalized = dict(controls)
    custom_rules = " ".join(str(controls.get("side_caption_custom_rules", "")).split())[:1000].strip()
    side_upper = max(
        SIDE_CAPTION_MIN_CHARS,
        min(SIDE_CAPTION_MAX_CHARS, int(controls.get("side_caption_max_chars", SIDE_CAPTION_MAX_CHARS))),
    )
    side_minimum = max(
        SIDE_CAPTION_MIN_CHARS,
        min(side_upper, int(controls.get("side_caption_min_chars", SIDE_CAPTION_MIN_CHARS))),
    )
    normalized.update(
        side_caption_min_chars=side_minimum,
        side_caption_max_chars=side_upper,
        side_caption_custom_rules=custom_rules,
    )
    return normalized


class AnalysisValidationError(ValueError):
    code = "VLM-004"


def _unique_json_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise AnalysisValidationError("模型回傳重複 JSON 欄位；不可選擇性覆寫語意")
        value[key] = item
    return value


def _reject_json_constant(_value: str) -> None:
    raise AnalysisValidationError("模型回傳非有限 JSON 數值")


def analysis_json_decoder() -> json.JSONDecoder:
    return json.JSONDecoder(object_pairs_hook=_unique_json_members, parse_constant=_reject_json_constant)


def _validate_unicode(value: Any) -> None:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AnalysisValidationError("模型文字不可包含未配對 Unicode surrogate") from exc
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_unicode(key)
            _validate_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _validate_unicode(item)


def analysis_result_schema(version: object, *, include_visible_detail: bool = False) -> dict:
    if version == LEGACY_SCHEMA_VERSION:
        return LEGACY_V4_JSON_SCHEMA
    if version == PREVIOUS_SCHEMA_VERSION:
        return V5_ANALYSIS_JSON_SCHEMA
    if version != SCHEMA_VERSION:
        raise AnalysisValidationError("analysis.schema_version 不支援的版本")
    return OBSERVATION_ANALYSIS_JSON_SCHEMA if include_visible_detail else ANALYSIS_JSON_SCHEMA


def json_schema_for_stage(
    stage: str, *, caption_controls: dict[str, Any] | None = None,
    schema_version: int = SCHEMA_VERSION, include_visible_detail: bool = False,
) -> dict[str, Any]:
    if stage == "provider_contract_level2":
        return deepcopy(PROVIDER_CONTRACT_JSON_SCHEMA)
    if schema_version not in {PREVIOUS_SCHEMA_VERSION, SCHEMA_VERSION}:
        raise ValueError("不支援的模型輸出 Schema 版本")
    schema = deepcopy(analysis_result_schema(schema_version, include_visible_detail=include_visible_detail))
    if caption_controls:
        controls = normalize_caption_controls(caption_controls)
        if schema_version == PREVIOUS_SCHEMA_VERSION:
            minimum = max(LEGACY_SIDE_CAPTION_MIN_CHARS, min(
                LEGACY_SIDE_CAPTION_MAX_CHARS, int(caption_controls.get("side_caption_min_chars", LEGACY_SIDE_CAPTION_MIN_CHARS)),
            ))
            maximum = max(minimum, min(
                LEGACY_SIDE_CAPTION_MAX_CHARS, int(caption_controls.get("side_caption_max_chars", LEGACY_SIDE_CAPTION_MAX_CHARS)),
            ))
        else:
            minimum = controls["side_caption_min_chars"]
            maximum = controls["side_caption_max_chars"]
        schema["schema"]["properties"]["side_caption"].update(
            minLength=minimum, maxLength=maximum,
        )
    return schema


def _validate(value: Any, schema: dict[str, Any], path: str) -> None:
    if "anyOf" in schema:
        for choice in schema["anyOf"]:
            try:
                _validate(value, choice, path)
                return
            except AnalysisValidationError:
                pass
        raise AnalysisValidationError(f"{path} 格式不合法")
    kind = schema["type"]
    valid_type = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "integer": type(value) is int,
        "number": type(value) in (int, float),
        "null": value is None,
    }[kind]
    if not valid_type:
        raise AnalysisValidationError(f"{path} 必須是 {kind}")
    if "const" in schema and value != schema["const"]:
        raise AnalysisValidationError(f"{path} 不支援的版本")
    if "enum" in schema and value not in schema["enum"]:
        raise AnalysisValidationError(f"{path} 不允許的值")
    if kind == "object":
        if set(value) != set(schema["required"]):
            raise AnalysisValidationError(f"{path} 欄位不符合 Schema")
        for key, item in value.items():
            _validate(item, schema["properties"][key], f"{path}.{key}")
    elif kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise AnalysisValidationError(f"{path} 數量不合法")
        for item in value:
            _validate(item, schema["items"], path)
        if len(set(value)) != len(value):
            raise AnalysisValidationError(f"{path} 不可重複")
    elif kind in {"integer", "number"}:
        if not schema.get("minimum", value) <= value <= schema.get("maximum", value) or not math.isfinite(value):
            raise AnalysisValidationError(f"{path} 數值超出範圍")
    elif kind == "string" and not schema.get("minLength", 0) <= len(value.strip()) <= schema.get(
        "maxLength", len(value)
    ):
        raise AnalysisValidationError(f"{path} 長度不合法")


def visible_caption(value: str) -> str:
    if any(ch in value for ch in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"):
        return ""
    return value.strip() if any(unicodedata.category(ch)[0] in "LNPS" for ch in value) else ""


def validate_model_response(raw: str | dict, *, caption_controls: dict[str, Any] | None = None,
                            schema_version: int = SCHEMA_VERSION) -> dict:
    """Normalize conservative category duplicates and orientation contradictions.

    Only bounded category lists are deduplicated. Missing fields, invalid
    enums/types, nonfinite scores and safety fields still fail strict validation.
    Never invent a rotation or increase its confidence.
    """
    if isinstance(raw, str):
        try:
            raw = analysis_json_decoder().decode(raw)
        except json.JSONDecodeError as exc:
            raise AnalysisValidationError("模型回傳無效 JSON") from exc
    if schema_version == SCHEMA_VERSION and isinstance(raw, dict):
        caption = raw.get("side_caption")
        if isinstance(caption, str):
            text = caption.strip()
            quoted = len(text) >= 2 and (text[0], text[-1]) in {('"', '"'), ("'", "'"), ("「", "」"), ("“", "”")}
            if not visible_caption(caption) or text.startswith(("*", "#", "```", "> ")) or quoted:
                raise AnalysisValidationError("side_caption 必須是無外層引號或 Markdown 的單行句子")
    # Landmark is optional wire evidence, stored independently of v4/v5/v6 scores.
    if schema_version == SCHEMA_VERSION and isinstance(raw, dict):
        raw = {key: value for key, value in raw.items() if key != "landmark"}
        if "visible_detail" in raw:
            # A poor optional observation must never discard a paid score and caption.
            detail = raw["visible_detail"]
            if isinstance(detail, str) and len(detail.strip()) <= VISIBLE_DETAIL_MAX_CHARS and all(c.isprintable() for c in detail.strip()):
                raw["visible_detail"] = detail.strip()
            else:
                del raw["visible_detail"]
    _validate_unicode(raw)
    value = to_taiwan_traditional(deepcopy(raw), protected=PROTOCOL_ENUM_VALUES)
    if schema_version == SCHEMA_VERSION and isinstance(value, dict) and isinstance(value.get("side_caption"), str):
        value["side_caption"] = value["side_caption"].strip()
    # Models sometimes repeat a category once per person. Preserve ordering
    # and raw trace evidence; never repair malformed, oversized or unknown tags.
    if schema_version == SCHEMA_VERSION and isinstance(value, dict):
        categories = value.get("types")
        if isinstance(categories, list) and 1 <= len(categories) <= 3 and all(
            isinstance(category, str) for category in categories
        ):
            value["types"] = list(dict.fromkeys(categories))
        orientation = value.get("visual_orientation")
        evidence = orientation.get("evidence") if isinstance(orientation, dict) else None
        if isinstance(orientation, dict) and isinstance(evidence, list) and 1 <= len(evidence) <= 6 and all(
            isinstance(code, str) for code in evidence
        ):
            orientation["evidence"] = list(dict.fromkeys(evidence))
    _validate(value, json_schema_for_stage(
        "single", caption_controls=caption_controls, schema_version=schema_version,
        include_visible_detail=isinstance(value, dict) and "visible_detail" in value,
    )["schema"], "analysis")
    if not isinstance(value, dict):
        raise AnalysisValidationError("analysis 必須是 object")
    orientation = value["visual_orientation"]
    if orientation["rotation_cw"] is None:
        orientation["ambiguous"] = True
    if "insufficient_visual_cues" in orientation["evidence"]:
        orientation.update(
            rotation_cw=None,
            ambiguous=True,
            confidence=min(orientation["confidence"], 0.5),
            evidence=["insufficient_visual_cues"],
        )
    return validate_analysis_result(value, accepted_versions=frozenset({schema_version}))


def validate_analysis_result(
    raw: str | dict,
    *,
    accepted_versions: frozenset[int] = SUPPORTED_ANALYSIS_SCHEMA_VERSIONS,
) -> dict:
    if isinstance(raw, str):
        try:
            raw = analysis_json_decoder().decode(raw)
        except json.JSONDecodeError as exc:
            error = AnalysisValidationError("模型回傳無效 JSON")
            error.code = "VLM-003"
            raise error from exc
    _validate_unicode(raw)
    value = to_taiwan_traditional(deepcopy(raw), protected=PROTOCOL_ENUM_VALUES)
    if not isinstance(value, dict):  # Narrow the type after the schema validator accepts it.
        raise AnalysisValidationError("analysis 必須是 object")
    version = value.get("schema_version")
    if type(version) is not int or version not in accepted_versions:
        raise AnalysisValidationError("analysis.schema_version 不支援的版本")
    schema = analysis_result_schema(version, include_visible_detail="visible_detail" in value)
    if version == SCHEMA_VERSION and isinstance(value.get("side_caption"), str):
        value["side_caption"] = value["side_caption"].strip()
    _validate(value, schema["schema"], "analysis")
    orientation = value["visual_orientation"]
    if orientation["rotation_cw"] is None and not orientation["ambiguous"]:
        raise AnalysisValidationError("rotation_cw=null 必須 ambiguous=true")
    evidence = orientation["evidence"]
    if "insufficient_visual_cues" in evidence:
        if (
            len(evidence) != 1
            or orientation["rotation_cw"] is not None
            or not orientation["ambiguous"]
            or orientation["confidence"] > 0.5
        ):
            raise AnalysisValidationError(
                "insufficient_visual_cues 必須獨立、rotation_cw=null、ambiguous=true 且 confidence <= 0.5"
            )
    for key in (("caption", "side_caption") if version == LEGACY_SCHEMA_VERSION else ("side_caption",)):
        value[key] = value[key].strip()
    return value
