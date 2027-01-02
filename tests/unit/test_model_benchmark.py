from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from inktime.app.providers.base import ProviderResponse, Usage
from inktime.app.services.model_benchmark import (
    BenchmarkError,
    ModelBenchmarkService,
    _load_golden_records,
    _production_ranking_score,
    _select_benchmark_records,
)
from tests.unit.test_analysis_schema import valid_result


def _axes():
    return ModelBenchmarkService.build_axes(
        provider="offline-synthetic",
        models=["offline/offline-model"],
        image_sides=[512],
        prompt_profiles=["default"],
        variants=[False],
        reasoning_efforts=["none"],
    )


def test_benchmark_profiles_have_distinct_supported_wire_contracts_and_duplicate_axes_are_removed(tmp_path):
    axes = ModelBenchmarkService.build_axes(
        provider="openrouter", models=["openai/gpt-6-luna", "openai/gpt-6-luna"],
        image_sides=[512], prompt_profiles=["default", "advanced"],
        variants=[False], reasoning_efforts=["none"],
    )
    assert len(axes) == 2
    image = tmp_path / "benchmark.jpg"
    Image.new("RGB", (64, 64), "orange").save(image)
    service = ModelBenchmarkService()
    bodies = []
    for axis in axes:
        provider = service._provider(axis)
        try:
            body = provider.build_analysis_request_body(
                image_path=image, model=axis.model, detail="high", stage="single", max_tokens=2048,
                reasoning_effort="none",
            )
            body.pop("session_id", None)
            bodies.append(body)
        finally:
            provider.close()
    assert bodies[0] != bodies[1]
    assert "side_caption 自訂規則" in bodies[1]["messages"][0]["content"]


def _golden_expected():
    return {
        "memory_score": 80,
        "visual_score": 75,
        "special_level": 1,
        "types": ["風景"],
        "should_keep": True,
        "rotation_cw": 0,
        "ambiguous": False,
    }


def test_live_benchmark_requires_explicit_confirmation():
    with pytest.raises(BenchmarkError, match="confirm-live-quality"):
        ModelBenchmarkService().run_live(
            axes=_axes(),
            sample_count=1,
            seed="test",
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            max_requests=2,
            max_cost=1,
            dataset=Path("approved.json"),
        )


def test_benchmark_excludes_never_upload_and_ineligible_records():
    selected, excluded = _select_benchmark_records(
        [
            {"photo_id": "private", "never_upload": True},
            {"photo_id": "inactive", "active": False},
            {"photo_id": "eligible", "active": True, "eligible": True},
        ],
        sample_count=10,
        seed="test",
    )
    assert [row["photo_id"] for row in selected] == ["eligible"]
    assert excluded["never_upload"] == 1
    assert excluded["inactive"] == 1


def test_golden_manifest_uses_canonical_exclusion_flags_before_network(tmp_path):
    expected = _golden_expected()
    (tmp_path / "inactive.jpg").write_bytes(b"fixture")
    (tmp_path / "eligible.jpg").write_bytes(b"fixture")
    (tmp_path / "private.jpg").write_bytes(b"fixture")
    manifest = {
        "version": "inktime-golden-v1",
        "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
        "items": [
            {"id": "inactive", "image": "inactive.jpg", "expected": expected, "inactive": True},
            {"id": "eligible", "image": "eligible.jpg", "expected": expected, "ineligible": True},
            {"id": "private", "image": "private.jpg", "expected": expected, "never_upload": True},
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    records = _load_golden_records(path)
    selected, excluded = _select_benchmark_records(records, sample_count=10, seed="test")
    assert selected == []
    assert excluded["inactive"] == 1
    assert excluded["ineligible"] == 1
    assert excluded["never_upload"] == 1

    class FailingProviderFactory:
        def __call__(self, **_kwargs):
            raise AssertionError("fully excluded manifest must not construct a Provider")

    report = ModelBenchmarkService(provider_factory=FailingProviderFactory()).run_live(
        axes=_axes(),
        sample_count=10,
        seed="test",
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        max_requests=2,
        max_cost=1,
        dataset=path,
        confirm_live_quality=True,
    )
    assert report["network_invocations"] == 0


def test_golden_manifest_missing_flag_is_excluded_without_existing_image(tmp_path):
    expected = _golden_expected()
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": "inktime-golden-v1",
                "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
                "items": [
                    {
                        "id": "missing",
                        "image": "missing.jpg",
                        "expected": expected,
                        "missing": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    records = _load_golden_records(path)
    selected, excluded = _select_benchmark_records(records, sample_count=10, seed="missing")
    assert selected == []
    assert excluded["missing"] == 1


def test_golden_manifest_unknown_field_fails_closed_before_network(tmp_path):
    manifest = {
        "version": "inktime-golden-v1",
        "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
        "items": [
            {
                "id": "item",
                "image": "item.jpg",
                "active": True,
                "expected": _golden_expected() | {"unexpected": True},
            }
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "item.jpg").write_bytes(b"fixture")

    with pytest.raises(BenchmarkError, match="未知欄位"):
        _load_golden_records(path)


def test_benchmark_ranking_uses_production_weighted_ordering():
    lower_weighted = {
        "memory_score": 0,
        "visual_score": 100,
        "local_quality_score": 50,
        "special_level": 0,
    }
    memory_weighted = {
        "memory_score": 100,
        "visual_score": 0,
        "local_quality_score": 0,
        "special_level": 0,
    }
    assert sum(lower_weighted.values()) > sum(memory_weighted.values())
    assert _production_ranking_score(lower_weighted) < _production_ranking_score(memory_weighted)


def test_offline_benchmark_reports_no_network_or_production_mutation():
    report = ModelBenchmarkService().run_offline(axes=_axes(), sample_count=1, seed="test")
    assert report["mode"] == "offline-contract"
    assert report["network_invocations"] == 0
    assert report["production_mutations"] == 0
    assert report["quality_metrics"] is None
    assert report["ranking_metrics"] is None
    assert report["ranking_policy"]["ranking_rule_version"] == "ranking-v5-ai-first"
    assert report["ranking_policy"]["ranking_weights"] == {
        "memory": 67.0,
        "visual": 33.0,
        "local_quality": 0.0,
    }
    assert report["ranking_policy"]["favorite_special_level_policy"]["applied"] is False


class _LiveMetricProvider:
    def __init__(self, *, invalid_first: bool):
        self.invalid_first = invalid_first
        self.analyze_count = 0
        self.last_request_metrics = {}

    def validate_config(self):
        return True, "ok"

    def analyze(self, **_kwargs):
        self.analyze_count += 1
        if self.invalid_first and self.analyze_count == 1:
            content = json.dumps(valid_result(types=["未知分類"]), ensure_ascii=False)
        else:
            content = json.dumps(valid_result(), ensure_ascii=False)
        return ProviderResponse(content, Usage(input_tokens=10, output_tokens=5, provider_reported_cost=0.1))

    def repair_json(self, **_kwargs):
        return ProviderResponse(json.dumps(valid_result(), ensure_ascii=False), Usage(input_tokens=4, output_tokens=2))

    def estimate_cost(self, _model, _usage):
        return None

    def close(self):
        return None


class _UnknownCostFailureProvider(_LiveMetricProvider):
    def analyze(self, **_kwargs):
        raise TimeoutError("synthetic provider timeout")


def _live_manifest(tmp_path: Path) -> Path:
    expected = _golden_expected()
    items = []
    for index in range(2):
        image_name = f"live-{index}.jpg"
        Image.new("RGB", (32, 32), "white").save(tmp_path / image_name, format="JPEG")
        items.append(
            {
                "id": f"live-{index}",
                "image": image_name,
                "expected": expected,
                "expected_score": 1.0,
            }
        )
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": "inktime-golden-v1",
                "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
                "items": items,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_live_metrics_separate_attempt_coverage_and_unknown_cost_denominator(tmp_path):
    manifest = _live_manifest(tmp_path)
    providers = []

    def factory(**_kwargs):
        provider = _LiveMetricProvider(invalid_first=True)
        providers.append(provider)
        return provider

    report = ModelBenchmarkService(provider_factory=factory).run_live(
        axes=_axes(),
        sample_count=2,
        seed="coverage",
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        max_requests=8,
        max_cost=1,
        dataset=manifest,
        confirm_live_quality=True,
    )
    metrics = report["axes"][0]["metrics"]
    assert metrics["selected_photos"] == 2
    assert metrics["attempted_photos"] == 1
    assert metrics["schema_valid_photos"] == 1
    assert metrics["quality_eligible_photos"] == 1
    assert metrics["ranking_eligible_photos"] == 1
    assert metrics["attempt_coverage_rate"] == 0.5
    assert metrics["schema_valid_coverage_rate"] == 1.0
    assert metrics["quality_coverage_rate"] == 1.0
    assert metrics["ranking_coverage_rate"] == 1.0
    assert metrics["unknown_cost_count"] == 1
    assert metrics["known_cost_total"] == 0.1
    assert metrics["cost_complete"] is False
    assert metrics["cost_denominator"] == "attempted_photos"
    assert metrics["avg_cost_per_attempted_photo"] is None
    assert metrics["avg_cost_per_photo"] is None
    assert metrics["quality_metrics"]["count"] == 1
    assert metrics["ranking_metrics"]["count"] == 1
    assert report["stopped_by_budget"] is True
    assert report["network_invocations"] == 3  # capability + vision + text-only repair
    assert len(providers) == 1


def test_live_budget_stop_still_emits_zero_denominator_axis_metrics(tmp_path):
    manifest = _live_manifest(tmp_path)

    def factory(**_kwargs):
        return _LiveMetricProvider(invalid_first=False)

    report = ModelBenchmarkService(provider_factory=factory).run_live(
        axes=_axes(),
        sample_count=2,
        seed="zero-denominator",
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        max_requests=1,
        max_cost=1,
        dataset=manifest,
        confirm_live_quality=True,
    )
    metrics = report["axes"][0]["metrics"]
    assert metrics["selected_photos"] == 2
    assert metrics["attempted_photos"] == 0
    assert metrics["attempt_coverage_rate"] is None
    assert metrics["schema_valid_coverage_rate"] is None
    assert metrics["avg_cost_per_attempted_photo"] is None
    assert metrics["cost_per_1000_attempted_photos"] is None
    assert metrics["quality_metrics"]["count"] == 0
    assert metrics["ranking_metrics"]["count"] == 0


def test_live_unknown_cost_failure_stops_subsequent_provider_requests(tmp_path):
    manifest = _live_manifest(tmp_path)

    service = ModelBenchmarkService(
        provider_factory=lambda **_kwargs: _UnknownCostFailureProvider(invalid_first=False)
    )
    report = service.run_live(
        axes=_axes() * 2,
        sample_count=2,
        seed="unknown-failure",
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        max_requests=8,
        max_cost=1,
        dataset=manifest,
        confirm_live_quality=True,
    )
    metrics = report["axes"][0]["metrics"]
    assert metrics["attempted_photos"] == 1
    assert metrics["unknown_cost_count"] == 1
    assert report["stopped_by_budget"] is True
    assert report["network_invocations"] == 2
    assert len(report["axes"]) == 1


def test_golden_manifest_rejects_duplicate_ids_and_unknown_fields_before_provider(tmp_path):
    expected = _golden_expected()
    expected["unexpected"] = True
    (tmp_path / "one.jpg").write_bytes(b"fixture")
    (tmp_path / "two.jpg").write_bytes(b"fixture")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "version": "inktime-golden-v1",
                "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
                "items": [
                    {"id": "duplicate", "image": "one.jpg", "expected": expected},
                    {"id": "duplicate", "image": "two.jpg", "expected": expected},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BenchmarkError, match="未知欄位"):
        _load_golden_records(path)

    expected.pop("unexpected")
    path.write_text(
        json.dumps(
            {
                "version": "inktime-golden-v1",
                "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
                "items": [
                    {"id": "duplicate", "image": "one.jpg", "expected": expected},
                    {"id": "duplicate", "image": "two.jpg", "expected": expected},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BenchmarkError, match="duplicate item id"):
        _load_golden_records(path)

    path.write_text(
        json.dumps(
            {
                "version": "inktime-golden-v1",
                "dataset": {"id": "test", "source": "synthetic", "privacy": "non_private"},
                "items": [
                    {"id": "one", "image": "one.jpg", "expected": expected},
                    {"id": "two", "image": "./one.jpg", "expected": expected},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BenchmarkError, match="duplicate resolved image"):
        _load_golden_records(path)


@pytest.mark.parametrize(
    "case",
    ["mixed_orientation", "flat_missing_rotation", "flat_missing_ambiguous", "nested_missing_field"],
)
def test_golden_manifest_rejects_incomplete_or_mixed_orientation_aliases(tmp_path, case):
    path = _live_manifest(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    expected = payload["items"][0]["expected"]
    if case == "mixed_orientation":
        expected["visual_orientation"] = {"rotation_cw": 0, "ambiguous": False}
    elif case == "flat_missing_rotation":
        expected.pop("rotation_cw")
    elif case == "flat_missing_ambiguous":
        expected.pop("ambiguous")
    else:
        expected.pop("rotation_cw")
        expected.pop("ambiguous")
        expected["visual_orientation"] = {"rotation_cw": 0}
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(BenchmarkError, match="orientation"):
        _load_golden_records(path)


def test_golden_manifest_flat_orientation_is_loaded_as_canonical_fields(tmp_path):
    path = _live_manifest(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    expected = payload["items"][0]["expected"]
    expected["visual_orientation"] = {
        "rotation_cw": expected.pop("rotation_cw"),
        "ambiguous": expected.pop("ambiguous"),
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    records = _load_golden_records(path)
    canonical = records[0]["expected"]
    assert canonical["visual_orientation"] == {"rotation_cw": 0, "ambiguous": False}


@pytest.mark.parametrize("types", [None, "人物", [], ["人物", "人物"], ["unknown"], ["人物", "家庭", "旅行", "風景"], [{}]])
def test_golden_types_require_nonempty_unique_bounded_legal_values(types):
    from inktime.app.services.model_benchmark import _validate_manifest_expected
    expected = {"memory_score": 50, "visual_score": 50, "special_level": 0,
                "types": types, "should_keep": True,
                "visual_orientation": {"rotation_cw": 0, "ambiguous": False}}
    with pytest.raises(BenchmarkError, match="expected.types"):
        _validate_manifest_expected(expected)


def test_benchmark_bills_served_model_and_stops_on_unknown_price():
    from collections import defaultdict
    from unittest.mock import Mock

    provider = Mock()
    provider.estimate_cost.return_value = None
    metrics = defaultdict(int)
    response = ProviderResponse(content="{}", usage=Usage(input_tokens=12), served_model="served")
    assert ModelBenchmarkService._accumulate_usage(metrics, provider, "requested", response) == (None, False)
    provider.estimate_cost.assert_called_once_with("served", response.usage)
    assert metrics["unknown_cost_count"] == 1


def test_live_benchmark_checks_mode_and_original_bytes_before_provider(app, tmp_path):
    from hashlib import sha256

    manifest = _live_manifest(tmp_path)
    digest = sha256((tmp_path / "live-0.jpg").read_bytes()).hexdigest()
    settings = app.extensions["inktime_settings_repository"]
    library = app.extensions["inktime_photo_repository"].ensure_library("test", tmp_path)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            """INSERT INTO photos(id,library_id,relative_path,sha256,status,never_upload,created_at,updated_at)
               VALUES ('private',?,'different-name.jpg',?,'preprocessed',1,datetime('now'),datetime('now'))""",
            (library, digest),
        )

    def unexpected_provider(**kwargs):
        pytest.fail("no provider should be constructed")

    service = ModelBenchmarkService(
        provider_factory=unexpected_provider, budgets=app.extensions["inktime_budget_service"]
    )
    options = dict(axes=_axes(), sample_count=2, seed="consent", api_key="test-key",
                   base_url="https://openrouter.ai/api/v1", max_requests=4, max_cost=1,
                   dataset=manifest, confirm_live_quality=True)
    settings.update("analysis.execution_mode", "local_only", changed_by="test", source_ip="local")
    with pytest.raises(BenchmarkError, match="停用"):
        service.run_live(**options)
    settings.update("analysis.execution_mode", "local_with_manual_ai", changed_by="test", source_ip="local")
    report = service.run_live(**options)
    assert report["excluded_counts"]["never_upload"] == 2
    assert report["network_invocations"] == 0
