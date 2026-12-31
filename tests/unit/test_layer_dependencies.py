"""Keep existing layer exceptions visible while the public facades are migrated."""
import ast
from pathlib import Path


def _dependencies(root: Path) -> set[str]:
    result = set()
    for layer in ("api", "repositories"):
        for path in (root / layer).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                elif isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                else:
                    continue
                for module in modules:
                    target = module.removeprefix("inktime.app.")
                    forbidden = ("services.", "providers.") if layer == "repositories" else ("repositories.", "providers.")
                    if target.startswith(forbidden):
                        result.add(f"{path.relative_to(root).as_posix()} -> {target}")
    return result


def test_no_new_direct_data_or_provider_dependencies():
    root = Path(__file__).resolve().parents[2] / "inktime" / "app"
    existing = {
        "api/analysis_backfill.py -> repositories.analysis_reservations",
        "api/auth.py -> repositories.auth",
        "api/dashboard.py -> repositories.analysis_history",
        "api/device_auth.py -> repositories.devices",
        "api/devices.py -> repositories.devices",
        "api/devices.py -> repositories.offline_schedules",
        "api/display_history.py -> repositories.display_history",
        "api/jobs.py -> repositories.analysis_reservations",
        "api/operations.py -> repositories.photo_analysis_retention",
        "api/photos.py -> repositories.analysis_history",
        "api/photos.py -> repositories.photo_locations",
        "api/rendering.py -> repositories.jobs",
        "api/rendering.py -> repositories.settings",
        "api/resilience.py -> repositories.billable_operations",
        "api/review.py -> repositories.reviews",
        "api/scoring.py -> providers.config",
        "api/scoring.py -> providers.openai_compatible",
        "api/scoring.py -> repositories.billable_operations",
        "api/settings.py -> providers.base",
        "api/settings.py -> providers.config",
        "api/settings.py -> providers.openai_compatible",
        "api/settings.py -> providers.openai_responses",
        "api/settings.py -> repositories.billable_operations",
        "api/settings.py -> repositories.settings",
        "repositories/ai_traces.py -> providers.base",
        "repositories/billable_operations.py -> providers.base",
        "repositories/model_evidence.py -> providers.base",
        "repositories/model_evidence.py -> providers.openai_compatible",
        "repositories/model_evidence.py -> providers.openai_responses",
        "repositories/offline_schedules.py -> services.device_releases",
        "repositories/providers.py -> providers.base",
        "repositories/providers.py -> providers.config",
        "repositories/providers.py -> providers.openai_compatible",
        "repositories/providers.py -> providers.openai_models",
        "repositories/resilience.py -> services.usage_periods",
        "repositories/schedules.py -> services.display_prepare",
    }
    unexpected = _dependencies(root) - existing
    assert not unexpected, sorted(unexpected)
