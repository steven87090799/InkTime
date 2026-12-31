"""Bound reads of release metadata independently from image payloads."""
import json
import os
from pathlib import Path
import stat

MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def read_release_manifest(path: Path) -> dict:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink():
        raise ValueError("RENDER-010 Release Manifest 不接受符號連結")
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("RENDER-010 Release Manifest 不是一般檔案")
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("RENDER-010 Release Manifest 超過大小上限")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("RENDER-010 Release Manifest 巢狀過深") from exc
    if not isinstance(manifest, dict):
        raise ValueError("RENDER-010 Release Manifest 格式不合法")
    return manifest


def encode_release_manifest(manifest: dict) -> bytes:
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("RENDER-010 Release Manifest 超過大小上限")
    return raw
