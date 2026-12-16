"""Refuse stable latest alias regressions using the existing OCI image labels."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re


def stable_version(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)
    if match is None:
        raise ValueError("latest 版本必須是可辨識的 stable SemVer；不自動覆寫未知版本")
    return int(match[1]), int(match[2]), int(match[3])


def _versions(value) -> list[str]:
    if not isinstance(value, dict):
        raise ValueError("latest 缺少平台資料")
    versions = []
    for platform in ("linux/amd64", "linux/arm64"):
        image = value.get(platform)
        if not isinstance(image, dict):
            raise ValueError(f"latest 缺少 {platform}")
        if image.get("architecture", platform.split("/")[1]) != platform.split("/")[1] or image.get("os", "linux") != "linux":
            raise ValueError(f"latest 架構不符 {platform}")
        config = image.get("config", image.get("Config"))
        labels = config.get("Labels") if isinstance(config, dict) else None
        if not isinstance(labels, dict) or not labels.get("org.opencontainers.image.version"):
            raise ValueError(f"latest 缺少 {platform} 版本")
        versions.append(str(labels["org.opencontainers.image.version"]))
    return versions


def can_promote_latest(candidate: str, current_image=None) -> bool:
    desired = stable_version(candidate)
    if current_image is None:
        return True
    versions = {stable_version(value) for value in _versions(current_image)}
    if len(versions) != 1:
        raise ValueError("latest 的架構版本資訊缺少或不一致；保留目前 alias 待人工核對")
    return desired > next(iter(versions))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--current-image-json", type=Path)
    parser.add_argument("--current-digest")
    parser.add_argument("--candidate-digest")
    args = parser.parse_args()
    current = json.loads(args.current_image_json.read_text(encoding="utf-8")) if args.current_image_json else None
    if args.current_image_json and current is None:
        raise ValueError("latest image inspect 沒有可驗證的版本資訊")
    promote = can_promote_latest(args.candidate, current)
    same = current is not None and stable_version(_versions(current)[0]) == stable_version(args.candidate)
    if same and (not re.fullmatch(r"sha256:[a-f0-9]{64}", args.current_digest or "")
                 or args.candidate_digest != args.current_digest):
        raise ValueError("相同版本的 latest 與正式映像摘要不符")
    print("publish_latest=" + str(promote).lower())
    print("latest_release=" + str(promote or same).lower())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
