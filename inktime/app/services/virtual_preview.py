"""Ephemeral browser-test frames, outside the physical-release namespace."""
from __future__ import annotations

import re
import shutil
from datetime import timedelta
from pathlib import Path
import time
from typing import Any

from inktime.app.domain.rendering import AtomicReleasePublisher
from inktime.app.domain.rendering.release import release_metadata_guard


VIRTUAL_PREVIEW_RETENTION = timedelta(hours=24)
_VIRTUAL_RELEASE_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}", re.ASCII)
_MAX_PREVIEW_RELEASES = 16


class VirtualPreviewStore(AtomicReleasePublisher):
    def __init__(self, cache_dir: Path) -> None:
        super().__init__(cache_dir / "virtual-display")

    def stage(self, images, **kwargs: Any) -> dict:
        # Do not store profile pointers or use the production release coordinator.
        manifest = self.publish(images, **kwargs, activate=False)
        self.cleanup(keep=str(manifest["release_id"]))
        return manifest

    def release_directory(self, release_id: str) -> Path:
        if not _VIRTUAL_RELEASE_ID.fullmatch(release_id):
            raise ValueError("虛擬測試畫面識別碼不合法")
        return self.root / release_id

    def active_directory(self, release_id: str) -> Path:
        path = self.release_directory(release_id)
        if path.is_symlink() or path.stat().st_mtime < time.time() - VIRTUAL_PREVIEW_RETENTION.total_seconds():
            raise FileNotFoundError(path)
        return path

    def cleanup(self, *, keep: str | None = None) -> int:
        cutoff = time.time() - VIRTUAL_PREVIEW_RETENTION.total_seconds()
        removed = 0
        with release_metadata_guard(self.root):
            directories = []
            for path in self.root.iterdir():
                # Ignore all unrelated files; remove only our atomic output and
                # abandoned staging directories with the exact release format.
                identifier = path.name
                staging = path.name.startswith(".") and path.name.endswith(".tmp")
                if staging:
                    identifier = path.name[1:-4]
                if not _VIRTUAL_RELEASE_ID.fullmatch(identifier) or path.is_symlink():
                    continue
                try:
                    if not path.is_dir():
                        continue
                    modified = path.stat().st_mtime
                except FileNotFoundError:
                    continue
                if staging:
                    if modified < cutoff:
                        shutil.rmtree(path)
                        removed += 1
                elif identifier != keep:
                    directories.append((modified, path))
            directories.sort(reverse=True)
            spare = _MAX_PREVIEW_RELEASES - int(keep is not None)
            for index, (modified, path) in enumerate(directories):
                if index >= spare or modified < cutoff:
                    shutil.rmtree(path)
                    removed += 1
        return removed
