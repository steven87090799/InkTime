from __future__ import annotations

import json
import os
from hashlib import sha256

import pytest

from PIL import Image

from inktime.app.domain.photos import PhotoPreprocessor, ThumbnailCache
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.workers.scanner import PhotoScanner
from tests.unit.test_analysis_schema import valid_result


class CountingPreprocessor:
    def __init__(self) -> None:
        self.delegate = PhotoPreprocessor()
        self.calls: list[str] = []

    def analyze(self, path, **kwargs):
        self.calls.append(path.name)
        return self.delegate.analyze(path, **kwargs)


def make_scanner(app, tmp_path):
    preprocessor = CountingPreprocessor()
    scanner = PhotoScanner(
        PhotoRepository(app.extensions["inktime_database"]),
        preprocessor,
        ThumbnailCache(tmp_path / "cache"),
    )
    return scanner, preprocessor


def test_same_canonical_library_lock_blocks_second_scan_and_releases_on_failure(app, tmp_path, monkeypatch):
    root = tmp_path / "locked"
    root.mkdir()
    scanner, _ = make_scanner(app, tmp_path)
    identity = sha256(os.path.normcase(str(root.resolve())).encode("utf-8")).hexdigest()
    lock = scanner.repository.database.try_acquire_operation_lock("photo-scan-" + identity)
    assert lock is not None
    try:
        with pytest.raises(RuntimeError, match="SCAN-005"):
            scanner.scan("same", root / ".", build_thumbnails=False)
    finally:
        lock.close()
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic scanner failure")
    monkeypatch.setattr(scanner, "_scan_locked", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        scanner.scan("same", root)
    recovered = scanner.repository.database.try_acquire_operation_lock("photo-scan-" + identity)
    assert recovered is not None
    recovered.close()


def test_older_scan_cannot_mark_present_photos_missing_after_newer_scan_overwrites_marker(app, tmp_path):
    repository = PhotoRepository(app.extensions["inktime_database"])
    root = tmp_path / "interleaved"
    root.mkdir()
    for index in range(20):
        (root / f"present-{index}.jpg").write_bytes(b"synthetic-presence-fixture")
    library = repository.ensure_library("interleaved", root)
    with repository.database.transaction() as connection:
        connection.executemany("INSERT INTO photos(id,library_id,relative_path,status,lifecycle_status,created_at,updated_at) "
                               "VALUES (?,?,?,'preprocessed','active','2020-01-01','2020-01-01')",
                               [(f"interleaved-{index}", library, f"present-{index}.jpg") for index in range(20)])
    options = {"mode": "incremental", "trigger_source": "manual", "missing_threshold_ratio": 0.1}
    first = repository.begin_scan(library, root, **options)
    identifiers = [f"interleaved-{index}" for index in range(20)]
    repository.mark_seen_batch(first, identifiers)
    second = repository.begin_scan(library, root, **options)
    repository.mark_seen_batch(second, identifiers[:1])
    result = repository.finish_scan(first, counts={"checked": 20}, full_census=True, cancelled=False, major_io_errors=0)
    assert result["warning_code"] == "SCAN-MISSING-004"
    assert result["missing_marked_count"] == 0
    assert repository.finish_scan(first, counts={}, full_census=True, cancelled=False, major_io_errors=0) == result
    repository.finish_scan(second, counts={}, full_census=False, cancelled=True, major_io_errors=0)
    with repository.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos WHERE library_id=? AND lifecycle_status='active'", (library,)).fetchone()[0] == 20
    assert all((root / f"present-{index}.jpg").is_file() for index in range(20))


def test_unchanged_photo_skips_features_and_changed_content_invalidates_analysis(app, tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    source = root / "memory.png"
    Image.new("RGB", (80, 60), "navy").save(source)
    scanner, preprocessor = make_scanner(app, tmp_path)

    first = scanner.scan("家庭相簿", root, build_thumbnails=False)
    assert {
        key: first[key]
        for key in (
            "checked",
            "processed",
            "skipped",
            "new",
            "changed",
            "inherited",
            "failed",
            "excluded_videos",
        )
    } == {
        "checked": 1,
        "processed": 1,
        "skipped": 0,
        "new": 1,
        "changed": 0,
        "inherited": 0,
        "failed": 0,
        "excluded_videos": 0,
    }
    with app.extensions["inktime_database"].session() as connection:
        photo = connection.execute("SELECT id,sha256 FROM photos").fetchone()
    repository = app.extensions["inktime_photo_repository"]
    analysis = valid_result()
    repository.save_analysis(
        str(photo["id"]),
        None,
        "local",
        "local",
        "local",
        analysis,
        json.dumps(analysis, ensure_ascii=False),
    )

    unchanged = scanner.scan("家庭相簿", root, build_thumbnails=True)
    assert unchanged["checked"] == 1
    assert unchanged["processed"] == 0
    assert unchanged["skipped"] == 1
    assert preprocessor.calls == ["memory.png"]
    assert not (tmp_path / "cache" / f"{photo['sha256']}-512.jpg").exists()

    before_touch = source.stat()
    os.utime(
        source,
        ns=(before_touch.st_atime_ns, before_touch.st_mtime_ns + 1_000_000_000),
    )
    metadata_changed = scanner.scan("家庭相簿", root, build_thumbnails=False)
    assert metadata_changed["changed"] == 1
    assert metadata_changed["processed"] == 1
    with app.extensions["inktime_database"].session() as connection:
        preserved = connection.execute(
            "SELECT status,sha256 FROM photos WHERE id=?", (photo["id"],)
        ).fetchone()
        analysis_count = connection.execute(
            "SELECT COUNT(*) FROM photo_analysis WHERE photo_id=?", (photo["id"],)
        ).fetchone()[0]
    assert preserved["status"] == "analyzed"
    assert preserved["sha256"] == photo["sha256"]
    assert analysis_count == 1

    Image.new("RGB", (80, 60), "gold").save(source)
    changed_stat = source.stat()
    os.utime(
        source,
        ns=(changed_stat.st_atime_ns, changed_stat.st_mtime_ns + 1_000_000_000),
    )
    content_changed = scanner.scan("家庭相簿", root, build_thumbnails=False)
    assert content_changed["changed"] == 1
    assert content_changed["processed"] == 1
    assert preprocessor.calls == ["memory.png", "memory.png", "memory.png"]
    with app.extensions["inktime_database"].session() as connection:
        updated = connection.execute("SELECT id,status,sha256 FROM photos").fetchone()
        analysis_count = connection.execute("SELECT COUNT(*) FROM photo_analysis").fetchone()[0]
    assert updated["id"] == photo["id"]
    assert updated["status"] == "preprocessed"
    assert updated["sha256"] != photo["sha256"]
    assert analysis_count == 0


def test_new_path_is_processed_even_when_size_and_modified_time_match(app, tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    original = root / "original.png"
    Image.new("RGB", (48, 48), "green").save(original)
    scanner, preprocessor = make_scanner(app, tmp_path)

    scanner.scan("家庭相簿", root, build_thumbnails=False)
    with app.extensions["inktime_database"].session() as connection:
        photo_id = connection.execute("SELECT id FROM photos").fetchone()[0]
    renamed = root / "renamed.png"
    original.rename(renamed)

    result = scanner.scan("家庭相簿", root, build_thumbnails=False)
    assert result["checked"] == 1
    assert result["new"] == 0
    assert result["moved"] == 1
    assert result["processed"] == 1
    assert result["skipped"] == 0
    assert preprocessor.calls == ["original.png", "renamed.png"]
    with app.extensions["inktime_database"].session() as connection:
        photo = connection.execute("SELECT id,relative_path FROM photos").fetchone()
    assert photo["id"] == photo_id
    assert photo["relative_path"] == "renamed.png"


def test_scan_counts_videos_without_creating_photo_records(app, tmp_path):
    root = tmp_path / "mixed-media"
    root.mkdir()
    Image.new("RGB", (64, 64), "teal").save(root / "memory.jpg")
    (root / "live-photo.mov").write_bytes(b"not-decoded-because-video-is-excluded")
    scanner, _ = make_scanner(app, tmp_path)

    result = scanner.scan("混合媒體", root, build_thumbnails=False)

    assert result["checked"] == 1
    assert result["processed"] == 1
    assert result["excluded_videos"] == 1
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1


def test_new_analysis_job_selects_preprocessed_scan_results(app, tmp_path):
    root = tmp_path / "ready-for-analysis"
    root.mkdir()
    Image.effect_noise((640, 640), 100).convert("RGB").save(root / "new.jpg")
    scanner, _ = make_scanner(app, tmp_path)
    scanner.scan("待分析", root, build_thumbnails=False)

    job_id = app.extensions["inktime_job_service"].create_analysis_job(
        name="新照片分析",
        strategy="local",
        settings={},
        created_by="tester",
        budget_limit=None,
    )

    assert app.extensions["inktime_job_repository"].get(job_id)["total_items"] == 1


@pytest.mark.parametrize("mount_exposes_ctime", [True, False])
def test_same_size_and_mtime_replacement_and_nas_trash(app, tmp_path, monkeypatch, mount_exposes_ctime):
    root = tmp_path / "replacement"
    trash = root / "@Recycle"
    trash.mkdir(parents=True)
    source = root / "photo.bmp"
    Image.new("RGB", (80, 60), "red").save(source)
    (trash / "removed.bmp").write_bytes(source.read_bytes())
    scanner, _ = make_scanner(app, tmp_path)
    first = scanner.scan("replacement", root, build_thumbnails=False)
    assert first["checked"] == first["new"] == 1
    before = source.stat()
    Image.new("RGB", (80, 60), "blue").save(source)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert source.stat().st_size == before.st_size
    expected = source.read_bytes()
    if not mount_exposes_ctime:
        from inktime.app.workers import scanner as scanner_module
        get_attr = getattr

        def stat_metadata(subject, name, *default):
            if isinstance(subject, os.stat_result) and name == "st_ctime":
                return 0.0
            return get_attr(subject, name, *default)

        monkeypatch.setattr(scanner_module, "getattr", stat_metadata, raising=False)
    second = scanner.scan("replacement", root, build_thumbnails=False)
    assert second["changed"] == 1
    assert source.read_bytes() == expected
    with scanner.repository.database.session() as connection:
        assert connection.execute("SELECT sha256 FROM photos WHERE relative_path='photo.bmp'").fetchone()[0] == sha256(expected).hexdigest()


def test_interrupted_scan_does_not_mark_photos_missing(app, tmp_path, monkeypatch):
    root = tmp_path / "interrupt"
    root.mkdir()
    Image.new("RGB", (80, 60), "blue").save(root / "photo.bmp")
    scanner, _ = make_scanner(app, tmp_path)
    scanner.scan("interrupt", root, build_thumbnails=False)

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted census")

    monkeypatch.setattr(scanner.repository, "signatures_for_paths", fail)
    with pytest.raises(RuntimeError, match="interrupted census"):
        scanner.scan("interrupt", root, build_thumbnails=False)
    with scanner.repository.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM scan_runs WHERE status='running'").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM scan_runs WHERE status='failed' AND full_census=0").fetchone()[0] == 1
        assert connection.execute("SELECT lifecycle_status FROM photos WHERE relative_path='photo.bmp'").fetchone()[0] == "active"


def test_periodic_scan_recovery_only_marks_unlocked_scans(app, tmp_path):
    photos = app.extensions["inktime_photo_repository"]
    root = tmp_path.resolve()
    library_id = photos.ensure_library("crash recovery", root)
    lock = photos.try_acquire_scan_lock(root)
    assert lock is not None
    with lock:
        scan_id = photos.begin_scan(library_id, root, mode="incremental", trigger_source="test",
                                    missing_threshold_ratio=0.25)
        photos.recover_interrupted_scans()
        with photos.database.session() as connection:
            row = connection.execute("SELECT status FROM scan_runs WHERE id=?", (scan_id,)).fetchone()
            assert row["status"] == "running"
    photos.recover_interrupted_scans()
    with photos.database.session() as connection:
        row = connection.execute("SELECT status,full_census,warning_code FROM scan_runs WHERE id=?", (scan_id,)).fetchone()
        assert tuple(row) == ("failed", 0, "SCAN-INCOMPLETE")
