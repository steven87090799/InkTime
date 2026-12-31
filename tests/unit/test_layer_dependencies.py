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
                    base = node.module or ""
                    if node.level:
                        package = path.parent.relative_to(root).parts
                        base = ".".join(filter(None, (*package[:len(package) + 1 - node.level], base)))
                    base = base.removeprefix("inktime.app.")
                    if base in {"services", "repositories", "providers"}:
                        modules = [base + "." + alias.name for alias in node.names]
                    else:
                        modules = [base]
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


def test_layer_guard_covers_delayed_relative_and_package_imports(tmp_path):
    api = tmp_path / "api"
    api.mkdir()
    (api / "fixture.py").write_text(
        "def delayed():\n    from ..repositories import photos\n    from inktime.app.providers import base\n",
        encoding="utf-8",
    )
    assert _dependencies(tmp_path) == {
        "api/fixture.py -> repositories.photos",
        "api/fixture.py -> providers.base",
    }
