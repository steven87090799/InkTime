#!/usr/bin/env python3
"""Resolve target Linux wheels without installing or building application packages."""
import argparse
import json
import re
from packaging.utils import canonicalize_name
from packaging.version import Version
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def lock_lines(report: dict, target: str) -> list[str]:
    lines = [
        f"# Python 3.12 / Linux {target}; generated from requirements.txt.",
        "# Wheel hashes include all resolved transitive runtime dependencies.",
        "# Refresh with scripts/lock_runtime_dependencies.py.",
    ]
    if not report["install"]:
        raise ValueError(f"empty {target} resolution")
    names = set()
    for item in sorted(report["install"], key=lambda item: item["metadata"]["name"].lower()):
        metadata = item["metadata"]
        digest = item["download_info"]["archive_info"]["hashes"]["sha256"]
        name = canonicalize_name(metadata["name"], validate=True)
        Version(metadata["version"])
        if name in names or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"invalid {target} resolution: {name}")
        names.add(name)
        lines.append(f"{metadata['name']}=={metadata['version']} --hash=sha256:{digest}")
    return lines


def publish_locks(output: Path, resolved: dict[str, str]) -> None:
    if set(resolved) != {"amd64", "arm64"}:
        raise ValueError("both target architectures are required")
    with tempfile.TemporaryDirectory(dir=output, prefix=".locks-") as directory:
        staging = Path(directory)
        originals = {}
        for target, content in resolved.items():
            path = output / f"linux-{target}-py312.txt"
            originals[path] = path.read_bytes() if path.exists() else None
            (staging / path.name).write_text(content)
        replaced = []
        try:
            for path in originals:
                (staging / path.name).replace(path)
                replaced.append(path)
        except BaseException:
            for path in reversed(replaced):
                if originals[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    original = staging / path.name
                    original.write_bytes(originals[path])
                    original.replace(path)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "requirements-locks")
    parser.add_argument("--requirements", type=Path, default=ROOT / "requirements.txt")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        parser.error("Run with Python 3.12 (matching the container)")
    args.output.mkdir(parents=True, exist_ok=True)
    resolved = {}
    with tempfile.TemporaryDirectory(prefix="inktime-runtime-lock-") as temporary:
        for architecture, target in (("x86_64", "amd64"), ("aarch64", "arm64")):
            report = Path(temporary) / f"{target}.json"
            command = [
                sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed",
                "--only-binary=:all:", "--python-version", "3.12", "--implementation", "cp",
                "--abi", "cp312", "--abi", "abi3", "--abi", "none",
                "--index-url", "https://pypi.org/simple",
            ]
            for platform in ("manylinux_2_34", "manylinux_2_28", "manylinux_2_17", "manylinux2014"):
                command += ["--platform", f"{platform}_{architecture}"]
            command += ["--report", str(report), "-r", str(args.requirements.resolve())]
            subprocess.run(command, check=True)  # noqa: S603 -- argv only, fixed pip operation
            lines = lock_lines(json.loads(report.read_text()), target)
            resolved[target] = "\n".join(lines) + "\n"
    publish_locks(args.output, resolved)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
