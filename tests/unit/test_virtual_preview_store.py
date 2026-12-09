from __future__ import annotations

import os
import time

from inktime.app.services.virtual_preview import VirtualPreviewStore


def test_virtual_preview_cleanup_limits_storage_and_ignores_unrelated_entries(tmp_path):
    store = VirtualPreviewStore(tmp_path)
    stale_staging = store.root / ".20261204-000000-000000.tmp"
    stale_staging.mkdir()
    os.utime(stale_staging, (1, 1))
    unrelated = store.root / "unrelated"
    unrelated.mkdir()
    now = time.time()
    release_ids = [f"20261204-000000-{index:06x}" for index in range(18)]
    for index, release_id in enumerate(release_ids):
        path = store.release_directory(release_id)
        path.mkdir()
        os.utime(path, (now + index, now + index))

    # Even the oldest frame in this set survives if it belongs to the writer
    # performing cleanup; the next oldest inactive directories are removed.
    assert store.cleanup(keep=release_ids[0]) == 3
    assert store.active_directory(release_ids[0]).is_dir()
    assert not store.release_directory(release_ids[1]).exists()
    assert not store.release_directory(release_ids[2]).exists()
    assert not stale_staging.exists()
    assert unrelated.is_dir()
    assert set(path.name for path in store.root.iterdir() if path.is_dir()) == set(
        [release_ids[0], *release_ids[3:], unrelated.name]
    )
