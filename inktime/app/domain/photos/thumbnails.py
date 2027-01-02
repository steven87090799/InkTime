from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import tempfile
import time

from PIL import Image

from inktime.app.core.locks import fcntl
from inktime.app.domain.analysis.plan import AI_IMAGE_JPEG_QUALITY
from inktime.app.domain.photos.formats import (
    MAX_FILE_BYTES, DERIVATIVE_FORMAT, DERIVATIVE_SIZES, DERIVATIVE_VERSION, ImageSourceError, SourceVerification, load_rgb,
)


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_atime_ns, stat.st_ctime_ns


class _Inventory(list):
    def __init__(self):
        super().__init__()
        self.identity = {}


class ThumbnailCache:
    ALLOWED_SIZES = DERIVATIVE_SIZES
    LOCK_SHARDS = 256

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock_root = self.root / ".locks"
        if self.lock_root.is_symlink():
            raise ValueError("縮圖鎖定目錄不得為符號連結")
        self.lock_root.mkdir(mode=0o700, exist_ok=True)
        self.lock_root.chmod(0o700)
        self.cleanup_lock_path = self.lock_root / "cleanup.lock"

    @contextmanager
    def _cleanup_lock(self):
        descriptor = os.open(self.cleanup_lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        acquired = False
        try:
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
            yield acquired
        finally:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    @contextmanager
    def _generation_lock(self, cache_key: str, *, blocking: bool = True):
        """Lock one cache shard for generation, use, or nonblocking cleanup."""

        shard = int(sha256(cache_key.encode("ascii")).hexdigest()[:8], 16) % self.LOCK_SHARDS
        shard_path = self.lock_root / f"shard-{shard:03d}.lock"
        shard_descriptor = os.open(shard_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        acquired = False
        try:
            os.fchmod(shard_descriptor, 0o600)
            try:
                fcntl.flock(shard_descriptor, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            acquired = True
            yield True
        finally:
            if acquired:
                fcntl.flock(shard_descriptor, fcntl.LOCK_UN)
            os.close(shard_descriptor)

    @staticmethod
    def _validate(path: Path, size: int, expected_hash: str | None = None) -> bool:
        if path.is_symlink():
            return False
        try:
            if path.stat().st_size > 16 * 1024 * 1024:
                return False
            with Image.open(path) as image:
                marker = image.info.get("comment", b"")
                if expected_hash is not None and marker != f"InkTime:{expected_hash}:{size}".encode("ascii"):
                    return False
                if marker.startswith(b"InkTime:") and expected_hash is None:
                    if marker != f"InkTime:{path.name[:64]}:{size}".encode("ascii"):
                        return False
                if image.format != "JPEG":
                    return False
                width, height = image.size
                if width <= 0 or height <= 0 or max(width, height) > size:
                    return False
                image.load()  # JPEG verify() alone does not detect truncated pixel data.
            return True
        except (OSError, ValueError, Image.DecompressionBombError):
            return False

    @staticmethod
    def _content_sha256(path: Path) -> str:
        digest = sha256()
        import stat
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                raise ValueError("IMG-CHANGED 圖片來源不合法")
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                if stream.tell() > MAX_FILE_BYTES:
                    raise ValueError("IMG-CHANGED 圖片來源過大")
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _destination(self, content_hash: str, size: int) -> tuple[str, Path]:
        if size not in self.ALLOWED_SIZES:
            raise ValueError("縮圖尺寸只支援 512、1024 或 1600px")
        normalized_hash = content_hash.casefold()
        if not _SHA256.fullmatch(normalized_hash):
            raise ValueError("THUMB-002 縮圖內容雜湊必須是 SHA-256")
        return normalized_hash, self.root / f"{normalized_hash}-{DERIVATIVE_VERSION}-{size}.jpg"

    def _get_or_create_locked(self, source: Path, normalized_hash: str, destination: Path, size: int) -> Path:
        temporary: Path | None = None
        if destination.is_file() and self._validate(destination, size, normalized_hash):
            # Cache hits refresh recency for cleanup without rewriting the generated thumbnail.
            os.utime(destination, None)
            return destination
        handle = tempfile.NamedTemporaryFile(
            dir=self.root,
            prefix=f".{normalized_hash}-{size}-",
            suffix=".tmp",
            delete=False,
        )
        temporary = Path(handle.name)
        handle.close()
        try:
            with load_rgb(source, size, expected_content_sha256=normalized_hash) as image:
                image.save(temporary, format=DERIVATIVE_FORMAT, quality=AI_IMAGE_JPEG_QUALITY, optimize=True,
                           comment=f"InkTime:{normalized_hash}:{size}".encode("ascii"))
            if self._content_sha256(source) != normalized_hash:
                raise ImageSourceError("THUMB-004", "原始照片內容已在縮圖建立期間改變", 409)
            if not self._validate(temporary, size, normalized_hash):
                raise ImageSourceError("THUMB-003", "縮圖格式或尺寸驗證失敗", 503)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            self._fsync_directory(self.root)
            temporary = None
            os.utime(destination, None)
            return destination
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def get_or_create(self, source: Path, content_hash: str, size: int) -> Path:
        normalized_hash, destination = self._destination(content_hash, size)
        with self._generation_lock(destination.stem) as acquired:
            assert acquired
            return self._get_or_create_locked(source, normalized_hash, destination, size)

    @contextmanager
    def acquire_for_use(self, source: Path, content_hash: str, size: int, *, verify_source: bool = False,
                        source_verification: SourceVerification | None = None):
        """Keep this cache shard alive until the caller has finished reading it."""
        normalized_hash, destination = self._destination(content_hash, size)
        with self._generation_lock(destination.stem) as acquired:
            assert acquired
            verified = source_verification is not None and source_verification.matches(source, normalized_hash)
            if verify_source and not verified and self._content_sha256(source) != normalized_hash:
                raise ImageSourceError("THUMB-004", "原始照片內容已變更；請重新掃描後分析", 409)
            yield self._get_or_create_locked(source, normalized_hash, destination, size)

    @contextmanager
    def acquire_existing(self, content_hash: str, size: int):
        """Read a retained preview without requiring or recreating the original."""
        normalized, _ = self._destination(content_hash, size)
        sizes = sorted(self.ALLOWED_SIZES, key=lambda n: (n > size, abs(size - n)))
        for version in (f"-{DERIVATIVE_VERSION}", "-v1", ""):
            for candidate_size in sizes:
                destination = self.root / f"{normalized}{version}-{candidate_size}.jpg"
                with self._generation_lock(destination.stem) as acquired:
                    assert acquired
                    if (destination.is_symlink() or not destination.is_file()
                            or not self._validate(destination, candidate_size)):
                        continue
                    os.utime(destination, None)
                    if candidate_size <= size:
                        yield destination
                    else:
                        # Only a bounded, validated retained JPEG is decoded.
                        with tempfile.TemporaryDirectory(dir=self.root) as work:
                            small = Path(work) / "thumbnail.jpg"
                            with Image.open(destination) as image:
                                image.thumbnail((size, size), Image.Resampling.LANCZOS)
                                image.convert("RGB").save(small, format="JPEG", quality=AI_IMAGE_JPEG_QUALITY)
                            yield small
                    return
        yield None

    def size_bytes(self) -> int:
        return sum(path.stat().st_size for path in self.root.glob("*.jpg") if path.is_file())

    def clear(self) -> int:
        removed = 0
        for path in self.root.glob("*.jpg"):
            with self._generation_lock(path.stem, blocking=False) as acquired:
                if not acquired:
                    continue
                try:
                    path.unlink()
                    removed += 1
                except FileNotFoundError:
                    continue
        return removed

    def inventory(self, *, limit: int | None = None) -> list[tuple[Path, int, float, int, str]]:
        """Read cache metadata once so callers can bound their DB lookup."""
        entries = _Inventory()
        maximum = None if limit is None else max(1, int(limit))
        for path in self.root.glob("*.jpg"):
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                stat = path.stat()
            except FileNotFoundError:
                continue
            entries.identity[path] = _identity(stat)
            stem = path.stem.split("-", 1)[0].casefold()
            parsed = re.fullmatch(r"[a-f0-9]{64}(?:-v[12])?-(512|1024|1600)", path.stem)
            size = int(parsed[1]) if parsed else 0
            # Only generation and real use touch mtime. Maintenance JPEG
            # validation can change atime even on a read-only descriptor.
            entries.append((path, stat.st_size, stat.st_mtime, size, stem))
            if maximum is not None and len(entries) >= maximum:
                break
        return entries

    def _keep_preview(self, path: Path, stem: str) -> bool:
        # Keep one readable 512px copy, preferring the same versions as
        # acquire_existing. Without a valid basic copy preserve larger previews.
        for suffix in (f"-{DERIVATIVE_VERSION}", "-v1", ""):
            candidate = self.root / f"{stem}{suffix}-512.jpg"
            if candidate == path:
                return True
            if self._validate(candidate, 512):
                return False
        return True

    def estimate_cleanup(self, *, max_bytes: int, retention_days: int, active_hashes: set[str]) -> dict:
        inventory = self.inventory()
        candidates, checked = self._cleanup_candidates(
            max_bytes, retention_days, active_hashes, inventory, 500, "estimate"
        )
        retained = sum(row[1] for row in inventory if row[4] in active_hashes and row[3] == 512)
        return {"files": len(candidates), "bytes": sum(row[1] for row in candidates),
                "active_preview_budget_percent": round(100 * retained / max_bytes, 1) if max_bytes > 0 else None,
                "active_preview_bytes": retained, "active_previews_over_budget": retained > max_bytes,
                "checked": checked, "inventory": len(inventory)}

    def cleanup(
        self, *, max_bytes: int, retention_days: int, active_hashes: set[str],
        max_files_per_run: int = 500, max_bytes_per_run: int = 512 * 1024 * 1024,
        inventory: list[tuple[Path, int, float, int, str]] | None = None,
        retained_lookup=None, clean_orphans: bool = True,
    ) -> dict:
        with self._cleanup_lock() as acquired:
            if not acquired:
                return {"files": 0, "bytes": 0, "skipped": "cleanup_locked"}
            entries = inventory if inventory is not None else self.inventory()
            limit = max(1, int(max_files_per_run))
            candidates, _ = self._cleanup_candidates(max_bytes, retention_days, active_hashes, entries, limit, "cleanup", clean_orphans=clean_orphans)
            removed = released = 0
            for path, length, _, size, stem, identity in candidates[:limit]:
                if released + length > max(1, int(max_bytes_per_run)):
                    continue
                try:
                    with self._generation_lock(path.stem, blocking=False) as acquired:
                        if not acquired or path.is_symlink() or _identity(path.stat()) != identity:
                            continue
                        retained = retained_lookup([stem]) if retained_lookup else active_hashes
                        if not clean_orphans and stem not in retained:
                            continue
                        if stem in retained and size in self.ALLOWED_SIZES:
                            if self._validate(path, size) and self._keep_preview(path, stem):
                                continue
                        path.unlink()
                        released += length
                        removed += 1
                except FileNotFoundError:
                    continue
            return {"files": removed, "bytes": released}

    def _cleanup_candidates(self, max_bytes, retention_days, active_hashes, inventory, limit, mode, *, clean_orphans=True):
        retention_seconds = max(0, int(retention_days)) * 86400
        now = time.time()
        # Persist a separate cursor across worker restarts. A preview never
        # advances the real cleanup pass. Concurrent estimates are advisory.
        cursor = self.lock_root / (mode + ".cursor")
        try:
            with os.fdopen(os.open(cursor, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as source:
                previous = source.read(256)
        except (OSError, UnicodeError):
            previous = ""
        ordered = sorted(inventory, key=lambda row: row[0].name)
        start = next((i for i, row in enumerate(ordered) if row[0].name > previous), 0)
        window = (ordered[start:] + ordered[:start])[:limit]
        validate = {row[0] for row in window}
        if window:
            with tempfile.NamedTemporaryFile(dir=self.lock_root, mode="w", delete=False) as marker:
                marker.write(window[-1][0].name)
            os.replace(marker.name, cursor)
        entries = []
        total = sum(row[1] for row in inventory)
        selected = {}
        checked = 0
        for row in inventory:
            path, length, accessed, size, stem = row
            try:
                stat = path.stat()
                identity = getattr(inventory, "identity", {}).get(path, _identity(stat))
                if identity != _identity(stat) or length != stat.st_size or accessed != stat.st_mtime:
                    continue
                orphan = not _SHA256.fullmatch(stem) or stem not in active_hashes or size not in self.ALLOWED_SIZES
                if not orphan and path in validate:
                    checked += 1
                    orphan = not self._validate(path, size)
                    after = _identity(path.stat())
                    if identity[:4] != after[:4] or identity[-1] != after[-1]:
                        continue
                    identity = after
                if not orphan:
                    if path not in validate or self._keep_preview(path, stem):
                        continue
                    if size == 512:
                        orphan = True
                candidate = (*row, identity)
                if orphan and not clean_orphans:
                    continue
                if orphan or (retention_seconds and now - accessed > retention_seconds):
                    selected[path] = candidate
                    total -= length
                else:
                    entries.append(candidate)
            except FileNotFoundError:
                continue
        for candidate in sorted(entries, key=lambda row: (-row[3], row[2])):
            if total <= max(0, int(max_bytes)):
                break
            selected[candidate[0]] = candidate
            total -= candidate[1]
        return list(selected.values()), checked
