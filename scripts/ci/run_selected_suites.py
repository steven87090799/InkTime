"""Execute planner-selected Tier 1/2 owner regression suites.

The planner owns suite selection and this module owns the executable test
mapping. Heavy gates remain in their dedicated workflow jobs; this runner must
never silently discard an unknown suite.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterable, Mapping
import json
import subprocess
import sys
from pathlib import Path

# Make direct workflow invocation (`python scripts/ci/run_selected_suites.py`)
# resolve the repository's namespace package as well as module invocation.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.test_plan import (
    FULL_ONLY_TEST_PATH_REASONS,
    RUNNER_SUITE_TEST_PATHS,
    NON_EXECUTABLE_SUITES,
    SELECTED_SUITE_RUNNER,
    SUITE_EXECUTION_OWNERS,
)

# Integration tests omitted from a focused owner mapping must have an explicit
# full-only reason before they are intentionally treated that way.  The current
# hardening maps all known high-value provider/render cross-layer regressions,
# so this allowlist starts empty rather than silently blessing omissions.
FULL_ONLY_INTEGRATION_TESTS: dict[str, str] = dict(FULL_ONLY_TEST_PATH_REASONS)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def _test_target_errors(raw_path: str, repository_root: Path) -> list[str]:
    path = Path(raw_path)
    if path.is_absolute():
        return [f"{raw_path}: mapping must be repository-relative"]

    root = repository_root.resolve()
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return [f"{raw_path}: mapping escapes repository root"]

    if not target.exists():
        return [f"{raw_path}: path does not exist"]
    if target.is_file():
        errors = []
        if target.suffix != ".py":
            errors.append(f"{raw_path}: mapped file must be a .py test file")
        if not target.name.startswith("test_"):
            errors.append(f"{raw_path}: mapped file must start with test_")
        return errors
    if target.is_dir():
        if not any(
            candidate.is_file() and candidate.name.startswith("test_") and candidate.suffix == ".py"
            for candidate in target.rglob("test_*.py")
        ):
            return [f"{raw_path}: mapped directory contains no test_*.py"]
        return []
    return [f"{raw_path}: mapped path is neither a file nor a directory"]


def validate_runner_test_paths(
    paths: Iterable[str], *, repository_root: Path = REPOSITORY_ROOT
) -> list[str]:
    """Return deterministic validation errors for repository-owned pytest targets."""

    errors: list[str] = []
    for path in paths:
        errors.extend(_test_target_errors(path, repository_root))
    return errors


def validate_runner_suite_test_paths(
    mapping: Mapping[str, Iterable[str]] = RUNNER_SUITE_TEST_PATHS,
    *,
    repository_root: Path = REPOSITORY_ROOT,
) -> list[str]:
    """Validate every source-owned runner mapping against the repository root."""

    errors: list[str] = []
    for suite in sorted(mapping):
        for path in mapping[suite]:
            errors.extend(f"{suite}: {error}" for error in _test_target_errors(path, repository_root))
    for path, reason in sorted(FULL_ONLY_INTEGRATION_TESTS.items()):
        errors.extend(
            f"full-only integration: {error}"
            for error in _test_target_errors(path, repository_root)
        )
        if not reason.strip():
            errors.append(f"full-only integration: {path}: reason must not be empty")
    return errors


def _ordered_unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _remove_paths_covered_by_directories(paths: list[str]) -> list[str]:
    """Avoid passing the same test file both explicitly and via a directory."""

    directory_roots = [
        (REPOSITORY_ROOT / path).resolve()
        for path in paths
        if (REPOSITORY_ROOT / path).is_dir()
    ]
    if not directory_roots:
        return paths

    result: list[str] = []
    for path in paths:
        target = (REPOSITORY_ROOT / path).resolve()
        if target.is_file() and any(
            target != directory and target.is_relative_to(directory)
            for directory in directory_roots
        ):
            continue
        result.append(path)
    return result


def selected_runner_suites(selected_suites: Iterable[str]) -> list[str]:
    selected = list(selected_suites)
    known_suites = set(SUITE_EXECUTION_OWNERS) | NON_EXECUTABLE_SUITES
    unknown = sorted(set(selected) - known_suites)
    if unknown:
        raise ValueError(f"Unknown planner suite(s): {', '.join(unknown)}")

    runner_suites = [
        suite
        for suite in selected
        if suite not in NON_EXECUTABLE_SUITES
        and SUITE_EXECUTION_OWNERS[suite] == SELECTED_SUITE_RUNNER
    ]
    missing = sorted(set(runner_suites) - set(RUNNER_SUITE_TEST_PATHS))
    if missing:
        raise ValueError(f"Missing executable mapping for suite(s): {', '.join(missing)}")
    return _ordered_unique(runner_suites)


def selected_test_paths(selected_suites: Iterable[str]) -> tuple[list[str], list[str]]:
    runner_suites = selected_runner_suites(selected_suites)
    paths = _remove_paths_covered_by_directories(
        _ordered_unique(
            path
            for suite in runner_suites
            for path in RUNNER_SUITE_TEST_PATHS[suite]
        )
    )
    return runner_suites, paths


def _parse_suites(raw: str) -> list[str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("--suites-json must be valid JSON") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("--suites-json must contain a JSON array of strings")
    return value


def shard_test_paths(test_paths: Iterable[str], shard_count: int) -> list[list[str]]:
    """Partition whole test files once, preserving module fixture isolation.

    Test counts are a stable workload estimate, not measured runtime. Integration
    and security tests get extra weight because they commonly create an app/DB.
    Hosted duration reports allow subsequent tuning without importing tests here.
    """
    if shard_count < 1:
        raise ValueError("shard-count must be positive")
    files: set[str] = set()
    for raw_path in test_paths:
        target = REPOSITORY_ROOT / raw_path
        candidates = target.rglob("*.py") if target.is_dir() else [target]
        for candidate in candidates:
            if candidate.name.startswith("test_") or candidate.name.endswith("_test.py"):
                files.add(candidate.relative_to(REPOSITORY_ROOT).as_posix())
    if not files:
        raise ValueError("Selected test paths contain no test files")

    weighted: list[tuple[int, str]] = []
    for path in sorted(files):
        tree = ast.parse((REPOSITORY_ROOT / path).read_text(encoding="utf-8"))
        tests = sum(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
            for node in ast.walk(tree)
        )
        multiplier = 10 if path.startswith(("tests/integration/", "tests/security/")) else 1
        weighted.append((max(1, tests) * multiplier, path))

    shards: list[list[str]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count
    for weight, path in sorted(weighted, key=lambda item: (-item[0], item[1])):
        index = min(range(shard_count), key=lambda slot: (loads[slot], slot))
        shards[index].append(path)
        loads[index] += weight
    return shards


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suites-json", required=True)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--junit-xml")
    parser.add_argument("--shard-matrix", action="store_true")
    args = parser.parse_args()

    try:
        selected_suites = _parse_suites(args.suites_json)
        if not 0 <= args.shard_index < args.shard_count:
            raise ValueError("shard-index must be in [0, shard-count)")
        runner_suites, test_paths = selected_test_paths(selected_suites)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    mapping_errors = validate_runner_suite_test_paths()
    if mapping_errors:
        print(
            "ERROR: runner suite mapping is invalid: " + "; ".join(mapping_errors),
            file=sys.stderr,
        )
        return 2

    if not runner_suites:
        if args.shard_matrix:
            print("[0]")
            return 0
        print("No Tier 1/2 owner regression suites selected; dedicated gates own the rest.")
        return 0

    path_errors = validate_runner_test_paths(test_paths)
    if path_errors:
        print(
            "ERROR: executable suite mapping references invalid path(s): "
            + "; ".join(path_errors),
            file=sys.stderr,
        )
        return 2

    if args.shard_matrix:
        files = shard_test_paths(test_paths, 1)[0]
        # Small owner selections stay on one runner; broad diffs use at most four.
        count = min(4, max(1, (len(files) + 19) // 20))
        print(json.dumps(list(range(count))))
        return 0
    if args.shard_count > 1:
        test_paths = shard_test_paths(test_paths, args.shard_count)[args.shard_index]
    print(f"Selected owner suites: {', '.join(runner_suites)}", flush=True)
    print(f"Shard: {args.shard_index + 1}/{args.shard_count}", flush=True)
    print(f"Selected pytest paths: {', '.join(test_paths)}", flush=True)
    if not test_paths:
        print("Empty shard: selected files are owned by the other shards.")
        return 0
    report_args = [f"--junitxml={args.junit_xml}"] if args.junit_xml else []
    # Every pytest path comes from the source-owned mapping and was validated above.
    return subprocess.run(  # noqa: S603
        [
            sys.executable, "-m", "pytest", "-m", "not performance",
            "--durations=30", *report_args, *test_paths,
        ],
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
