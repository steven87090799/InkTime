from __future__ import annotations

import json
import pytest

from inktime.app.domain.analysis.schema import (
    ANALYSIS_JSON_SCHEMA,
    LEGACY_V4_JSON_SCHEMA,
    AnalysisValidationError,
    REQUIRED_FIELDS,
    json_schema_for_stage,
    validate_analysis_result,
    validate_model_response,
)


def content_filter_result(code=None, confidence=0.97, **updates):
    value = {
        category: {"detected": category == code, "confidence": confidence}
        for category in ("sexualized_content", "explicit_nudity", "female_glamour_portrait")
    }
    value.update(updates)
    return value


def valid_result(**updates):
    value = {
        "schema_version": 6,
        "types": ["人物", "日常"],
        "memory_score": 72,
        "visual_score": 81,
        "special_level": 2,
        "side_caption": "釣竿伸向雲層深處。",
        "content_filter": content_filter_result(),
        "display_exclusion": {"category": "none", "confidence": 0.97},
        "visual_orientation": {
            "rotation_cw": 0,
            "confidence": 0.97,
            "ambiguous": False,
            "evidence": ["faces_upright", "horizon_level"],
        },
    }
    value.update(updates)
    return value


def legacy_v4_result(**updates):
    value = {key: item for key, item in valid_result(schema_version=4).items() if key != "display_exclusion"} | {
        "special_codes": ["meaningful_activity"],
        "people_count": 1,
        "caption": "男子在河畔持釣竿，背景為開闊天空與河岸，身旁草地上的釣具清楚可見。",
        "subject_position": "center",
        "text_safe_area": "bottom_right",
    }
    value.update(updates)
    return value


def test_strict_schema_accepts_expected_result():
    assert validate_analysis_result(json.dumps(valid_result(), ensure_ascii=False)) == valid_result()


def test_optional_observation_does_not_invalidate_a_paid_caption():
    assert validate_model_response(valid_result(visible_detail="三雙筷子"))["visible_detail"] == "三雙筷子"
    for unusable in (None, ["多個細節"], "兩行\n細節", "字" * 41):
        assert validate_model_response(valid_result(visible_detail=unusable)) == valid_result()
    assert validate_model_response(valid_result(visible_detail=""))["visible_detail"] == ""


@pytest.mark.parametrize("field", sorted(REQUIRED_FIELDS))
def test_every_v6_field_is_required(field):
    value = valid_result()
    del value[field]
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(value)


@pytest.mark.parametrize(
    "extra",
    [
        "memory_grade",
        "beauty_grade",
        "technical_quality_score",
        "emotion_score",
        "reason",
        "reason_codes",
        "details",
        "should_keep",
        "bonus",
        "caption",
        "special_codes",
        "people_count",
        "subject_position",
        "text_safe_area",
    ],
)
def test_rejects_obsolete_or_server_owned_fields(extra):
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(valid_result(**{extra: 1}))


@pytest.mark.parametrize("version", [1, 2, 3, 7, True, 5.0])
def test_only_v4_v5_and_v6_are_supported(version):
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(valid_result(schema_version=version))


@pytest.mark.parametrize(
    "field,value",
    [
        ("memory_score", True),
        ("memory_score", -1),
        ("visual_score", 101),
        ("visual_score", float("nan")),
        ("visual_score", float("inf")),
        ("memory_score", "72"),
        ("special_level", 2.5),
        ("special_level", True),
        ("special_level", 5),
        ("types", []),
        ("types", ["人物", "人物"]),
        ("types", ["人物", "日常", "活動", "旅行"]),
        ("side_caption", ""),
        ("side_caption", "字" * 21),
        ("content_filter", {"exclude_code": "screenshot", "confidence": 0.99}),
        ("content_filter", {"exclude_code": "none", "confidence": 0.99, "exclude": True}),
        ("content_filter", {"exclude_code": "none", "confidence": 0.99}),
    ],
)
def test_invalid_values_fail(field, value):
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(valid_result(**{field: value}))


@pytest.mark.parametrize(
    "rotation,confidence,ambiguous,evidence,valid",
    [
        (None, 0.95, True, ["insufficient_visual_cues"], False),
        (None, 0.2, True, ["insufficient_visual_cues"], True),
        (None, 0.2, False, ["insufficient_visual_cues"], False),
        (90, 0.95, False, ["faces_upright"], True),
        (270, 0.9, False, ["text_upright"], True),
        (None, 0.5, True, ["insufficient_visual_cues"], True),
        (0, 0.2, False, ["insufficient_visual_cues"], False),
        (180, 0.9, False, ["insufficient_visual_cues"], False),
        (0, 0.7, False, ["insufficient_visual_cues", "faces_upright"], False),
    ],
)
def test_orientation_consistency(rotation, confidence, ambiguous, evidence, valid):
    value = valid_result(
        visual_orientation=dict(
            rotation_cw=rotation, confidence=confidence, ambiguous=ambiguous, evidence=evidence
        )
    )
    if valid:
        assert validate_analysis_result(value)["visual_orientation"] == value["visual_orientation"]
    else:
        with pytest.raises(AnalysisValidationError):
            validate_analysis_result(value)


def test_model_orientation_normalization_is_conservative_and_keeps_input_immutable():
    value = valid_result(visual_orientation={
        "rotation_cw": 90, "confidence": 0.9, "ambiguous": False,
        "evidence": ["faces_upright", "insufficient_visual_cues"],
    })
    result = validate_model_response(value)
    assert result["visual_orientation"] == {
        "rotation_cw": None, "confidence": 0.5, "ambiguous": True,
        "evidence": ["insufficient_visual_cues"],
    }
    assert value["visual_orientation"]["rotation_cw"] == 90
    assert validate_analysis_result(result) == result


def test_model_category_duplicates_are_repaired_without_mutating_raw_evidence():
    value = valid_result(types=["人物", "日常", "人物"])
    result = validate_model_response(value)
    assert result["types"] == ["人物", "日常"]
    assert value["types"] == ["人物", "日常", "人物"]
    assert validate_analysis_result(result) == result
    with pytest.raises(AnalysisValidationError, match="不可重複"):
        validate_analysis_result(value)


@pytest.mark.parametrize("categories", [
    [], ["人物"] * 4, ["未知分類", "未知分類"], ["人物", 1],
])
def test_category_repair_does_not_accept_malformed_or_oversized_output(categories):
    with pytest.raises(AnalysisValidationError):
        validate_model_response(valid_result(types=categories))


def test_repeated_orientation_evidence_is_normalized_without_changing_direction_or_raw_input():
    value = valid_result(visual_orientation={
        "rotation_cw": 0, "confidence": 0.97, "ambiguous": False,
        "evidence": ["faces_upright", "faces_upright"],
    })
    result = validate_model_response(value)
    assert result["visual_orientation"] == {**value["visual_orientation"], "evidence": ["faces_upright"]}
    assert value["visual_orientation"]["evidence"] == ["faces_upright", "faces_upright"]
    with pytest.raises(AnalysisValidationError, match="不可重複"):
        validate_analysis_result(value)


@pytest.mark.parametrize("evidence", [["faces_upright"] * 7, ["unknown", "unknown"], ["faces_upright", 1]])
def test_evidence_deduplication_keeps_size_enum_and_type_guards(evidence):
    value = valid_result(visual_orientation={
        "rotation_cw": 0, "confidence": 0.97, "ambiguous": False, "evidence": evidence,
    })
    with pytest.raises(AnalysisValidationError):
        validate_model_response(value)


@pytest.mark.parametrize("field,invalid", [
    ("confidence", "0.9"), ("confidence", float("nan")), ("confidence", 2),
    ("rotation_cw", 45), ("ambiguous", "false"), ("evidence", ["invalid"]),
])
def test_model_normalization_still_rejects_invalid_schema(field, invalid):
    value = valid_result()
    value["visual_orientation"][field] = invalid
    with pytest.raises(AnalysisValidationError):
        validate_model_response(value)


def test_model_normalization_does_not_fill_missing_fields_or_remove_safety_fields():
    value = valid_result()
    del value["visual_orientation"]["rotation_cw"]
    with pytest.raises(AnalysisValidationError):
        validate_model_response(value)
    value = valid_result()
    value["content_filter"]["unexpected"] = False
    with pytest.raises(AnalysisValidationError):
        validate_model_response(value)


@pytest.mark.parametrize("stage", ["single", "full", "stage_one", "scoring_test"])
def test_single_schema_for_every_photo_stage(stage):
    assert json_schema_for_stage(stage) == ANALYSIS_JSON_SCHEMA
    schema = json_schema_for_stage(stage, caption_controls={"side_caption_min_chars": 8})["schema"]
    assert set(schema["properties"]) == REQUIRED_FIELDS
    assert not schema["additionalProperties"]
    for key in ("content_filter", "visual_orientation"):
        assert not schema["properties"][key]["additionalProperties"]


def test_text_is_traditional_chinese():
    result = validate_analysis_result(
        valid_result(
            side_caption="树影沿着小路慢慢展开。",
        )
    )
    assert "樹影" in result["side_caption"]


def test_side_caption_controls_cannot_publish_a_contract_the_validator_rejects():
    schema = json_schema_for_stage('full', caption_controls={
        'side_caption_min_chars': 0, 'side_caption_max_chars': 20,
    })['schema']['properties']['side_caption']
    assert schema['minLength'] == 1 and schema['maxLength'] == 20


def test_sixteen_character_requests_preserve_stored_twenty_character_results():
    result = valid_result(side_caption='山' * 20)
    assert validate_analysis_result(result)['side_caption'] == '山' * 20
    with pytest.raises(AnalysisValidationError):
        validate_model_response(result, caption_controls={'side_caption_max_chars': 16})
    assert validate_model_response(
        valid_result(side_caption='山' * 16), caption_controls={'side_caption_max_chars': 16},
    )['side_caption'] == '山' * 16


def test_historical_v5_has_independent_contract_and_fixed_ranking():
    from inktime.app.domain.analysis.schema import V5_ANALYSIS_JSON_SCHEMA
    from inktime.app.domain.analysis.scoring import calculate_ranking_score

    historical = {
        "schema_version": 5, "types": ["日常"], "memory_score": 80, "visual_score": 60,
        "special_level": 0, "side_caption": "晨光照進安靜的廚房。", "content_filter": content_filter_result(),
        "visual_orientation": {"rotation_cw": 0, "confidence": 0.9,
                               "ambiguous": False, "evidence": ["horizon_level"]},
    }
    assert set(historical) == set(V5_ANALYSIS_JSON_SCHEMA["schema"]["properties"])
    assert calculate_ranking_score(validate_analysis_result(historical)) == 73.4
    with pytest.raises(AnalysisValidationError):
        validate_model_response(historical)


def test_v6_exact_fields_and_legacy_v4_remains_readable():
    assert set(ANALYSIS_JSON_SCHEMA["schema"]["properties"]) == REQUIRED_FIELDS
    assert "display_exclusion" not in LEGACY_V4_JSON_SCHEMA["schema"]["properties"]
    assert {"caption", "people_count", "special_codes"} <= set(LEGACY_V4_JSON_SCHEMA["schema"]["properties"])
    assert validate_analysis_result(legacy_v4_result()) == legacy_v4_result()


def test_new_model_ingress_rejects_legacy_v4():
    with pytest.raises(AnalysisValidationError):
        validate_model_response(legacy_v4_result())


@pytest.mark.parametrize("length,valid", [(0, False), (1, True), (20, True), (21, False)])
def test_side_caption_length_contract(length, valid):
    value = valid_result(side_caption="字" * length)
    if valid:
        assert validate_analysis_result(value)["side_caption"] == "字" * length
    else:
        with pytest.raises(AnalysisValidationError):
            validate_analysis_result(value)


@pytest.mark.parametrize("caption", [" ", "\t\n", "\u3000"])
def test_v6_caption_cannot_disappear_after_trimming(caption):
    for validator in (validate_model_response, validate_analysis_result):
        with pytest.raises(AnalysisValidationError):
            validator(valid_result(side_caption=caption))


def test_v6_custom_caption_minimum_applies_to_visible_text():
    with pytest.raises(AnalysisValidationError):
        validate_model_response(
            valid_result(side_caption=" 字 "),
            caption_controls={"side_caption_min_chars": 3, "side_caption_max_chars": 20},
        )


@pytest.mark.parametrize("code", ["sexualized_content", "explicit_nudity", "female_glamour_portrait"])
@pytest.mark.parametrize("invalid", [
    {"detected": True},
    {"detected": "true", "confidence": 0.95},
    {"detected": 1, "confidence": 0.95},
    {"detected": True, "confidence": float("nan")},
    {"detected": False, "confidence": 1.1},
    {"detected": True, "confidence": 0.95, "exclude": True},
])
def test_each_content_classification_is_strict(code, invalid):
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(valid_result(content_filter=content_filter_result(**{code: invalid})))


@pytest.mark.parametrize("code", ["sexualized_content", "explicit_nudity", "female_glamour_portrait"])
def test_no_content_classification_can_be_omitted(code):
    content = content_filter_result()
    del content[code]
    with pytest.raises(AnalysisValidationError):
        validate_analysis_result(valid_result(content_filter=content))


def test_frozen_caption_limits_are_enforced_by_local_wire_validator():
    controls = {"side_caption_min_chars": 8, "side_caption_max_chars": 10}
    assert validate_model_response(valid_result(side_caption="甲" * 9), caption_controls=controls)
    with pytest.raises(AnalysisValidationError):
        validate_model_response(valid_result(side_caption="甲" * 11), caption_controls=controls)


@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```", "模型結果：{}"])
def test_duplicate_model_members_are_rejected_before_wrapper_normalization(wrap):
    from inktime.app.domain.analysis.json_repair import extract_json_value
    raw = json.dumps(valid_result(), ensure_ascii=False)
    raw = raw.replace('"memory_score": 72', '"memory_score": 20, "memory_score": 72')
    with pytest.raises(AnalysisValidationError, match="重複 JSON"):
        extract_json_value(wrap.format(raw))
    with pytest.raises(AnalysisValidationError, match="重複 JSON"):
        validate_model_response(raw)
    with pytest.raises(AnalysisValidationError, match="重複 JSON"):
        validate_analysis_result(raw)


def test_nested_duplicate_safety_members_cannot_silently_overwrite_detection():
    raw = json.dumps(valid_result(), ensure_ascii=False)
    raw = raw.replace('"detected": false', '"detected": true, "detected": false', 1)
    with pytest.raises(AnalysisValidationError, match="重複 JSON"):
        validate_model_response(raw)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_json_constants_fail_before_semantic_normalization(constant):
    raw = json.dumps(valid_result()).replace('"memory_score": 72', f'"memory_score": {constant}')
    with pytest.raises(AnalysisValidationError):
        validate_model_response(raw)


def test_unpaired_surrogate_cannot_reach_database_or_utf8_rendering():
    value = valid_result(side_caption="時光停在此刻" + chr(0xDEAD) + "之間。")
    for payload in (value, json.dumps(value)):
        with pytest.raises(AnalysisValidationError, match="Unicode"):
            validate_model_response(payload)
        with pytest.raises(AnalysisValidationError, match="Unicode"):
            validate_analysis_result(payload)


def test_huge_integer_score_is_a_schema_error_without_float_overflow():
    with pytest.raises(AnalysisValidationError):
        validate_model_response(valid_result(memory_score=10**400))


def test_optional_visual_landmark_does_not_change_stored_analysis_or_trigger_repair():
    from inktime.app.domain.analysis.schema import validate_model_response
    from inktime.app.providers.openai_compatible import _json_schema_for_provider
    original = valid_result()
    for evidence in ({'name': '臺北101', 'confidence': 0.98}, {'name': 'invalid', 'confidence': 'unknown'}):
        assert validate_model_response(original | {'landmark': evidence}) == original
    current = _json_schema_for_provider('openrouter', 'single', caption_controls=None,
                                        prompt_version='photo-analysis-v6-literary20-landmarks-20261026')
    assert 'landmark' in current['schema']['required']
    frozen = _json_schema_for_provider('openrouter', 'single', caption_controls=None,
                                       prompt_version='photo-analysis-v6-literary20-20261021')
    assert 'landmark' not in frozen['schema']['properties']



@pytest.mark.parametrize("caption", ["第一行\n第二行", '"光影慢慢走遠。"', "# 光影慢慢走遠。", "* 光影慢慢走遠。"])
def test_new_model_caption_rejects_presentation_wrappers_without_breaking_stored_reads(caption):
    value = valid_result(side_caption=caption)
    with pytest.raises(AnalysisValidationError, match="單行句子"):
        validate_model_response(value)
    assert validate_analysis_result(value)["side_caption"] == caption


def test_model_caption_keeps_user_requested_flexible_lower_bound():
    assert validate_model_response(valid_result(side_caption="靜。"))["side_caption"] == "靜。"
