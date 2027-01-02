from __future__ import annotations

from inktime.app.domain.analysis.plan import (
    AI_IMAGE_JPEG_QUALITY,
    build_analysis_plan,
    canonical_json,
    fingerprint,
    normalize_analysis_plan,
    reusable_analysis_fingerprint,
    stored_analysis_fingerprint,
)


def _plan(**changes):
    values = {
        "strategy": "smart_two_stage",
        "provider_route": [{"name": "primary", "priority": 1}],
        "low_model": "small",
        "high_model": "large",
        "stage_two_threshold": 65,
        "scoring_profile_id": "rules-1",
        "caption_controls": {"caption_variants_enabled": True},
        "prompt_version": "prompt-1",
        "high_image_max_side": 1600,
    }
    values.update(changes)
    return build_analysis_plan(**values)


def test_analysis_plan_is_canonical_non_secret_and_input_specific():
    plan = _plan()
    assert plan["strategy"] == "single"
    assert plan["analysis_call_policy"]["max_image_calls_per_photo"] == 1
    assert plan["vision_input"]["max_side"] == 1600
    assert "low_model" not in plan
    assert "high_model" not in plan
    assert "stage_two_threshold" not in plan
    assert "api_key" not in canonical_json(plan).casefold()
    assert fingerprint(plan) == fingerprint(_plan())
    assert fingerprint(plan) != fingerprint(_plan(prompt_version="prompt-2"))
    assert fingerprint(plan) != fingerprint(_plan(high_image_max_side=1024))
    assert plan["reasoning_effort"] == "none"
    assert fingerprint(plan) != fingerprint(_plan(reasoning_effort="low"))


def test_legacy_rules_without_digest_cannot_share_provider_result():
    from inktime.app.domain.analysis.plan import effective_provider_contract
    plan = {
        "provider_route": [{"provider_id": "p", "config_revision": "v1", "model": "vision"}],
        "scoring_rules": "first",
    }
    first = effective_provider_contract(plan, "p", "vision")
    assert first is not None
    assert first != effective_provider_contract(plan | {"scoring_rules": "second"}, "p", "vision")


def test_reuse_ignores_local_scoring_metadata_but_keeps_model_contract():
    plan = _plan()
    local_changes = plan | {
        "scoring_profile_id": "renamed", "ranking_weights": {"memory": 60},
        "favorite_bonus": 9, "favorite_override": False,
    }
    assert fingerprint(local_changes) != fingerprint(plan)
    assert reusable_analysis_fingerprint(local_changes) == reusable_analysis_fingerprint(plan)
    assert "ranking_weights" not in normalize_analysis_plan(local_changes)
    assert "favorite_bonus" not in normalize_analysis_plan(local_changes)
    assert "favorite_override" not in normalize_analysis_plan(local_changes)
    for changed in (
        _plan(prompt_version="changed"), _plan(scoring_rules="changed rubric"),
        _plan(caption_controls={"copy_banned_words": ["changed"]}),
        _plan(high_image_max_side=1024), _plan(high_model="different-model"),
    ):
        assert reusable_analysis_fingerprint(changed) != reusable_analysis_fingerprint(plan)


def test_repair_policy_is_frozen_bounded_and_legacy_plans_are_upgraded():
    plan = _plan(repair_policy={"model": "repair-a", "max_tokens": 99999})
    assert plan["repair_policy"] == {
        "enabled": False,
        "model": "repair-a",
        "max_tokens": 1200,
        "max_attempts": 1,
        "text_only": True,
    }
    legacy = normalize_analysis_plan({"strategy": "single", "model": "vision-a"})
    assert legacy["repair_policy"]["model"] == "vision-a"
    assert legacy["repair_policy"]["max_attempts"] == 1
    assert legacy["repair_policy"]["text_only"] is True


def test_repair_policy_does_not_change_vision_input_contract():
    first = _plan(repair_policy={"model": "repair-a", "max_tokens": 256})
    second = _plan(repair_policy={"model": "repair-b", "max_tokens": 1200})
    assert first["vision_input"] == second["vision_input"]


def test_old_plan_pixel_version_upgrades_without_mutating_historical_plan():
    old = _plan()
    old["vision_input"]["preprocessing_version"] = "vision-input-v2"
    executed = normalize_analysis_plan(old)
    assert executed["vision_input"]["preprocessing_version"] == "vision-input-v3"
    assert old["vision_input"]["preprocessing_version"] == "vision-input-v2"
    assert fingerprint(old) != fingerprint(executed)


def test_default_production_vision_input_is_1024_high_jpeg88_and_single_call():
    plan = _plan(high_image_max_side=1024, caption_controls={"caption_variants_enabled": False})

    assert plan["vision_input"] == {
        "detail": "high",
        "max_side": 1024,
        "jpeg_quality": AI_IMAGE_JPEG_QUALITY,
        "exif_transpose": True,
        "preprocessing_version": "vision-input-v3",
    }
    assert AI_IMAGE_JPEG_QUALITY == 88
    assert plan["analysis_call_policy"] == {
        "max_image_calls_per_photo": 1,
        "repair_calls_are_text_only": True,
        "legacy_two_stage_replay": False,
    }
    assert plan["repair_policy"]["max_attempts"] == 1
    assert plan["repair_policy"]["text_only"] is True


def test_pending_identity_matches_stored_results_and_ignores_display_repair():
    plan = _plan()
    identity = dict(plan)
    identity.pop("caption_display_controls")
    identity.pop("repair_policy")
    assert stored_analysis_fingerprint(plan) == fingerprint(identity)
    changed = dict(plan, caption_display_controls={"layout": "side"}, repair_policy={"enabled": False})
    assert stored_analysis_fingerprint(changed) == stored_analysis_fingerprint(plan)
    assert stored_analysis_fingerprint(dict(plan, prompt_version="changed")) != stored_analysis_fingerprint(plan)


def test_actual_provider_contract_survives_route_reorder_but_not_provider_changes():
    from copy import deepcopy
    from inktime.app.domain.analysis.plan import effective_provider_contract

    route = [{"provider_id": "a", "config_revision": "a-1", "model": "model-a"},
             {"provider_id": "b", "config_revision": "b-1", "model": "model-b"}]
    original = _plan(provider_route=route)
    reordered = deepcopy(original)
    reordered["provider_route"] = list(reversed(route))
    expected = effective_provider_contract(original, "b", "model-b")
    assert expected is not None
    assert effective_provider_contract(reordered, "b", "model-b") == expected
    reordered["provider_route"][0]["config_revision"] = "b-2"
    assert effective_provider_contract(reordered, "b", "model-b") != expected
    assert effective_provider_contract(original, "missing", "model-b") is None
    assert effective_provider_contract(original, "b", "other-model") is None
