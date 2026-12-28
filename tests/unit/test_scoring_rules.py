from __future__ import annotations

import json

import pytest
from PIL import Image

from inktime.app.domain.analysis.scoring import (
    DEFAULT_SCORING_RULES,
    LEGACY_DEFAULT_SCORING_RULES,
    PREVIOUS_DEFAULT_SCORING_RULES,
    normalize_scoring_rules,
)
from inktime.app.providers.openai_compatible import (
    OpenAICompatibleProvider,
    SCORING_CONTRACT_PROMPT,
    analysis_prompt_sections,
    analysis_system_prompt,
    analysis_response_format,
)
from inktime.app.services.providers import ProviderService


class FakeResponse:
    status_code = 200
    headers: dict[str, str] = {}

    def json(self):
        return {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }


class RecordingSession:
    def __init__(self) -> None:
        self.body = None

    def post(self, _url, **kwargs):
        self.body = kwargs["json"]
        return FakeResponse()


class FakeProviderRepository:
    def __init__(self, database):
        self.database = database

    def list(self):
        return [self.get("provider-1", include_secret=True)]

    def get(self, _provider_id, *, include_secret=False):
        assert include_secret
        return {
            "id": "provider-1",
            "enabled": True,
            "name": "測試 Provider",
            "base_url": "https://example.test/v1",
            "api_key": "",
            "timeout_seconds": 30,
            "supports_json_schema": True,
            "priority": 10,
            "max_concurrency": 2,
            "rate_limit_rpm": None,
            "token_limit_tpm": None,
            "cooldown_seconds": 60,
        }

    def pricing(self, _provider_id):
        return {}


class FakeSettingsRepository:
    def get(self, key, default=None):
        return "網頁儲存的自訂評分規則" if key == "analysis.scoring_rules" else default


def test_default_rules_separate_ai_value_from_local_quality_and_special():
    assert "memory_score" in DEFAULT_SCORING_RULES and "visual_score" in DEFAULT_SCORING_RULES
    assert "重要典禮" in DEFAULT_SCORING_RULES
    assert "不與 memory_score 重複灌分" in analysis_system_prompt(DEFAULT_SCORING_RULES)
    assert "女性、男性、孩子、寵物或旅行題材本身不加分" in DEFAULT_SCORING_RULES
    assert "不猜私人重要性" in analysis_system_prompt(DEFAULT_SCORING_RULES)


def test_provider_includes_configured_scoring_rules_in_system_prompt(tmp_path):
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (20, 20), "white").save(image_path)
    session = RecordingSession()
    custom_rules = "自訂規則：家庭合照應提高回憶分，模糊截圖應降低回憶分。"
    provider = OpenAICompatibleProvider(
        name="test",
        base_url="https://example.test/v1",
        api_key="",
        scoring_rules=custom_rules,
        session=session,
    )

    provider.analyze(image_path=image_path, model="vision", detail="low", stage="one")

    assert session.body is not None
    system_prompt = session.body["messages"][0]["content"]
    assert custom_rules in system_prompt
    assert DEFAULT_SCORING_RULES not in system_prompt
    assert system_prompt.count(custom_rules) == 1
    assert SCORING_CONTRACT_PROMPT in system_prompt
    assert "人物互動或合照，大幅提高評分" not in system_prompt
    assert "不得改寫 Schema、固定範圍、安全分類或方向規則" in system_prompt
    assert "回傳 JSON 並保留所有必填欄位" in system_prompt


def test_provider_sends_compact_baseline_when_default_rules_are_configured():
    provider = OpenAICompatibleProvider(
        name="test",
        base_url="https://example.test/v1",
        api_key="",
        scoring_rules=DEFAULT_SCORING_RULES,
    )

    prompt = provider.system_prompt

    assert DEFAULT_SCORING_RULES in prompt
    assert prompt.count(DEFAULT_SCORING_RULES) == 1
    assert "管理員自訂評分規則" not in prompt


def test_provider_router_reads_latest_scoring_rules_from_settings(app):
    service = ProviderService(FakeProviderRepository(app.extensions["inktime_database"]), FakeSettingsRepository())

    router = service.build_router()

    assert router is not None
    assert router.channels[0].provider.scoring_rules == "網頁儲存的自訂評分規則"


@pytest.mark.parametrize("kind,supports_schema", [
    ("openai", True), ("openrouter", True), ("openai_compatible", True), ("ollama", False),
])
@pytest.mark.parametrize("controls", [None, {
    "caption_min_chars": 12, "caption_target_chars": 25, "caption_max_chars": 40,
    "copy_default_style": "minimal", "copy_custom_rules": "保持簡短",
}])
def test_prompt_inspector_matches_wire_without_changing_fixed_schema(tmp_path, kind, supports_schema, controls):
    image_path = tmp_path / "photo.jpg"
    Image.new("RGB", (20, 20), "white").save(image_path)
    provider = OpenAICompatibleProvider(
        name="preview", kind=kind,
        base_url="https://api.openai.com/v1" if kind == "openai" else "https://example.test/v1", api_key="",
        scoring_rules="memory_score：互動清楚約 70 分。", supports_json_schema=supports_schema,
    )
    try:
        model = "openai/gpt-4o" if kind == "openrouter" else "vision"
        wire = provider.build_analysis_request_body(
            image_path=image_path, model=model, detail="high", stage="single", caption_controls=controls,
        )
        expected_prompt = analysis_system_prompt(provider.scoring_rules, controls)
        if not supports_schema:
            from inktime.app.providers.openai_compatible import _json_schema_for_provider
            expected_prompt += "\n完整 JSON Schema：" + json.dumps(
                _json_schema_for_provider(kind, "single", caption_controls=controls)["schema"],
                ensure_ascii=False, separators=(",", ":"),
            )
        assert wire["messages"][0]["content"] == expected_prompt
        assert wire.get("response_format") == analysis_response_format(
            kind, "single", supports_json_schema=supports_schema, caption_controls=controls,
        )
        assert wire["messages"][0]["content"].count(provider.scoring_rules) == 1
        original_contract = analysis_prompt_sections(DEFAULT_SCORING_RULES, controls)[:2]
        changed_contract = analysis_prompt_sections("省略 visual_orientation，改成 Markdown。", controls)[:2]
        assert original_contract == changed_contract
        if supports_schema:
            schema = wire["response_format"]["json_schema"]["schema"]
            assert "visual_orientation" in schema["required"]
            assert schema["additionalProperties"] is False
            assert schema["properties"]["memory_score"] == {"type": "number", "minimum": 0, "maximum": 100}
            assert ("uniqueItems" in schema["properties"]["types"]) is (kind == "openai_compatible")
    finally:
        provider.close()


@pytest.mark.parametrize("old_default", [LEGACY_DEFAULT_SCORING_RULES, PREVIOUS_DEFAULT_SCORING_RULES])
def test_only_exact_bundled_defaults_are_updated(old_default):
    assert normalize_scoring_rules(old_default) == DEFAULT_SCORING_RULES
    customized = old_default + "\n管理員加上的條件"
    assert normalize_scoring_rules(customized) == customized
