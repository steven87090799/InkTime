"""Bound reads of release metadata independently from image payloads."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import stat

from PIL import Image

MAX_PREVIEW_BYTES = 4 * 1024 * 1024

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


def read_panel_preview(path: Path, expected_sha256: str | None = None) -> bytes:
    """Check the exact bytes served or published, including legacy PNGs without a digest."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink():
        raise ValueError("RENDER-002 Preview 不接受符號連結")
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("RENDER-002 Preview 不是一般檔案")
        raw = stream.read(MAX_PREVIEW_BYTES + 1)
    if len(raw) > MAX_PREVIEW_BYTES:
        raise ValueError("RENDER-002 Preview 超過大小上限")
    if expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("RENDER-002 Preview 雜湊不符")
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            if image.size != (480, 800) or getattr(image, "n_frames", 1) != 1:
                raise ValueError("RENDER-002 Preview 尺寸不合法")
            image.verify()
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            image.load()
    except (Image.DecompressionBombError, OSError, SyntaxError, OverflowError) as exc:
        raise ValueError("RENDER-002 Preview 格式不合法") from exc
    return raw
