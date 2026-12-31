from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from PIL import Image, UnidentifiedImageError
from PIL.PngImagePlugin import PngInfo

from inktime.app.core.locks import fcntl


RENDERER_VERSION = "runtime-cache-image-v21-frozen-preview-mode"


class BoundedRenderCache:
    """Private, bounded PNG cache; it is never rooted in the Release directory."""

    def __init__(
        self,
        root: Path,
        *,
        max_entries: int = 256,
        max_bytes: int = 256 * 1024 * 1024,
        retention: timedelta = timedelta(days=7),
    ) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1024 * 1024, int(max_bytes))
        self.retention = retention
        self._lock = threading.Lock()
        self._metrics = {
            "hit": 0,
            "miss": 0,
            "write": 0,
            "corrupt": 0,
            "sync_count": 0,
            "sync_duration_ms": 0,
            "sync_duration_max_ms": 0,
            "preview_job_count": 0,
            "preview_job_duration_ms": 0,
            "preview_job_duration_max_ms": 0,
        }

    @staticmethod
    def fingerprint(values: dict[str, Any]) -> str:
        canonical = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        if len(key) != 64 or any(character not in "0123456789abcdef" for character in key):
            raise ValueError("invalid renderer cache key")
        return self.root / f"{key}.png"

    @contextmanager
    def _disk_lock(self):
        fd = os.open(self.root / ".render.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read_png(self, path: Path, key: str, fingerprint: dict[str, Any]) -> bytes:
        limit = min(self.max_bytes, 32 * 1024 * 1024)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            payload = stream.read(limit + 1)
        if len(payload) > limit:
            raise ValueError("oversize PNG")
        with Image.open(BytesIO(payload)) as opened:
            expected = fingerprint.get("render_settings", {}).get("output_dimensions")
            if expected is not None and tuple(expected) != opened.size:
                raise ValueError("cached dimensions disagree with render settings")
            binding = f"{key}:{opened.width}x{opened.height}"
            if (opened.format != "PNG" or max(opened.size) > 4096 or opened.width * opened.height > 8_000_000
                    or opened.info.get("InkTime") != binding):
                raise ValueError("invalid render cache dimensions or identity")
            opened.verify()
        return payload

    def get(self, fingerprint: dict[str, Any]) -> Image.Image | None:
        key = self.fingerprint(fingerprint)
        path = self._path(key)
        with self._lock, self._disk_lock():
            if path.is_symlink() or not path.is_file():
                self._metrics["miss"] += 1
                return None
            try:
                if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < (
                    datetime.now(timezone.utc) - self.retention
                ):
                    path.unlink(missing_ok=True)
                    self._metrics["miss"] += 1
                    return None
                payload = self._read_png(path, key, fingerprint)
                with Image.open(BytesIO(payload)) as opened:
                    image = opened.convert("RGB")
                os.utime(path, None, follow_symlinks=False)
            except (OSError, UnidentifiedImageError, ValueError, Image.DecompressionBombError, SyntaxError):
                path.unlink(missing_ok=True)
                self._metrics["corrupt"] += 1
                self._metrics["miss"] += 1
                return None
            self._metrics["hit"] += 1
            return image

    def get_bytes(self, fingerprint: dict[str, Any]) -> BytesIO | None:
        """Return a verified cache hit without decoding pixels in the Web thread."""

        key = self.fingerprint(fingerprint)
        path = self._path(key)
        with self._lock, self._disk_lock():
            if path.is_symlink() or not path.is_file():
                self._metrics["miss"] += 1
                return None
            try:
                if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < (
                    datetime.now(timezone.utc) - self.retention
                ):
                    path.unlink(missing_ok=True)
                    self._metrics["miss"] += 1
                    return None
                payload = self._read_png(path, key, fingerprint)
                os.utime(path, None, follow_symlinks=False)
            except (OSError, UnidentifiedImageError, ValueError, Image.DecompressionBombError, SyntaxError):
                path.unlink(missing_ok=True)
                self._metrics["corrupt"] += 1
                self._metrics["miss"] += 1
                return None
            self._metrics["hit"] += 1
            return BytesIO(payload)

    def put(self, fingerprint: dict[str, Any], image: Image.Image) -> str:
        key = self.fingerprint(fingerprint)
        destination = self._path(key)
        with self._lock, self._disk_lock():
            handle, temporary_name = tempfile.mkstemp(prefix=f".{key}-", suffix=".tmp", dir=self.root)
            os.close(handle)
            temporary = Path(temporary_name)
            try:
                metadata = PngInfo()
                metadata.add_text("InkTime", f"{key}:{image.width}x{image.height}")
                image.save(temporary, "PNG", optimize=True, pnginfo=metadata)
                os.replace(temporary, destination)
                self._metrics["write"] += 1
            finally:
                temporary.unlink(missing_ok=True)
            self._cleanup_locked()
        return key

    def _cleanup_locked(self) -> int:
        now = datetime.now(timezone.utc)
        entries: list[tuple[Path, float, int]] = []
        removed = 0
        for path in self.root.glob("*.png"):
            try:
                stat = path.lstat()
            except OSError:
                continue
            if datetime.fromtimestamp(stat.st_mtime, timezone.utc) < now - self.retention:
                path.unlink(missing_ok=True)
                removed += 1
            else:
                entries.append((path, stat.st_mtime, stat.st_size))
        entries.sort(key=lambda item: item[1])
        total = sum(item[2] for item in entries)
        while len(entries) > self.max_entries or total > self.max_bytes:
            path, _modified, size = entries.pop(0)
            path.unlink(missing_ok=True)
            total -= size
            removed += 1
        return removed

    def cleanup(self) -> int:
        with self._lock, self._disk_lock():
            return self._cleanup_locked()

    def observability(self) -> dict[str, int]:
        with self._lock:
            return dict(self._metrics)

    def record_duration(self, duration_ms: int, *, background: bool) -> None:
        prefix = "preview_job" if background else "sync"
        bounded = max(0, min(int(duration_ms), 24 * 60 * 60 * 1000))
        with self._lock:
            self._metrics[f"{prefix}_count"] += 1
            self._metrics[f"{prefix}_duration_ms"] += bounded
            self._metrics[f"{prefix}_duration_max_ms"] = max(
                self._metrics[f"{prefix}_duration_max_ms"], bounded
            )
