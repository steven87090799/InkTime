from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from PIL import Image
import pytest

from inktime.app.domain.analysis.plan import AI_IMAGE_JPEG_QUALITY
from inktime.app.domain.photos import PhotoPreprocessor, ThumbnailCache


def test_private_and_binary_exif_values_are_not_copied_to_sqlite():
    import json
    from inktime.app.domain.photos.preprocessing import _safe_exif_json, exif_for_display

    safe = json.loads(_safe_exif_json({
        "BodySerialNumber": "id", "MakerNote": b"secret", "UserComment": "private",
        "Model": b"binary", "Artist": "owner", "PrivateTag": "private",
        "Orientation": 6, "DateTimeOriginal": "2025:03:02 10:20:30", "Software": "Screenshot",
    }))
    assert safe == {"Orientation": "6", "DateTimeOriginal": "2025:03:02 10:20:30", "Software": "Screenshot"}
    legacy = json.dumps({**safe, "CameraSerialNumber": "old-id", "MakerNote": "private"})
    assert json.loads(exif_for_display(legacy)) == safe
    assert exif_for_display("[") == "{}"


def test_local_features_and_content_addressed_thumbnails(tmp_path):
    source = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 800), (180, 90, 40)).save(source)
    features = PhotoPreprocessor().analyze(source)
    assert len(features.sha256) == 64
    assert len(features.perceptual_hash) == 16
    assert len(features.difference_hash) == 16
    assert features.width == 1200
    assert 0 <= features.overexposed_ratio <= 1

    cache = ThumbnailCache(tmp_path / "cache")
    first = cache.get_or_create(source, features.sha256, 512)
    inode = first.stat().st_ino
    mtime = first.stat().st_mtime_ns
    second = cache.get_or_create(source, features.sha256, 512)
    assert first == second
    assert second.stat().st_mtime_ns >= mtime
    assert second.stat().st_ino == inode
    with Image.open(second) as thumbnail:
        assert max(thumbnail.size) == 512
        assert thumbnail.size == (512, 341)
    assert cache.size_bytes() > 0
    estimate = cache.estimate_cleanup(max_bytes=1, retention_days=1, active_hashes={features.sha256})
    assert estimate["active_preview_bytes"] == second.stat().st_size
    assert estimate["active_preview_budget_percent"] == 100 * second.stat().st_size
    assert estimate["active_previews_over_budget"] is True
    assert cache.clear() == 1


def test_thumbnail_generation_is_single_flight_atomic_and_validated(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (800, 600), "teal").save(source)
    digest = sha256(source.read_bytes()).hexdigest()
    cache = ThumbnailCache(tmp_path / "cache")

    with ThreadPoolExecutor(max_workers=12) as executor:
        paths = list(executor.map(lambda _index: cache.get_or_create(source, digest, 512), range(24)))

    assert len(set(paths)) == 1
    destination = paths[0]
    with Image.open(destination) as image:
        assert image.format == "JPEG"
        assert max(image.size) == 512
        image.verify()
    assert not list(cache.root.glob("*.tmp"))

    Image.new("RGB", (24, 24), "red").save(destination, "JPEG")
    with Image.open(cache.get_or_create(source, digest, 512)) as restored:
        assert restored.size == (512, 384)
    destination.write_bytes(b"corrupt")
    assert cache.get_or_create(source, digest, 512) == destination
    with Image.open(destination) as image:
        assert image.format == "JPEG"
        image.verify()


def test_ai_thumbnail_preserves_1024_exif_rgb_jpeg88_policy(tmp_path):
    source = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (1600, 800), "navy")
    exif = image.getexif()
    exif[274] = 6
    image.save(source, format="JPEG", exif=exif)
    digest = sha256(source.read_bytes()).hexdigest()

    thumbnail = ThumbnailCache(tmp_path / "cache").get_or_create(source, digest, 1024)

    assert AI_IMAGE_JPEG_QUALITY == 88
    with Image.open(thumbnail) as encoded:
        assert encoded.format == "JPEG"
        assert encoded.mode == "RGB"
        assert encoded.size == (512, 1024)
        assert encoded.getexif().get(274) is None


def test_thumbnail_failure_cleans_unique_temporary_file(tmp_path):
    source = tmp_path / "broken.jpg"
    source.write_bytes(b"not an image")
    cache = ThumbnailCache(tmp_path / "cache")

    with pytest.raises(OSError):
        cache.get_or_create(source, sha256(source.read_bytes()).hexdigest(), 512)

    assert not list(cache.root.glob("*.tmp"))


def test_thumbnail_rejects_source_that_no_longer_matches_content_hash(tmp_path):
    source = tmp_path / "changed.png"
    Image.new("RGB", (80, 60), "red").save(source)
    stale_digest = sha256(source.read_bytes()).hexdigest()
    Image.new("RGB", (80, 60), "blue").save(source)
    cache = ThumbnailCache(tmp_path / "cache")

    with pytest.raises(OSError, match="THUMB-004"):
        cache.get_or_create(source, stale_digest, 512)

    assert not list(cache.root.glob("*.tmp"))
    assert not list(cache.root.glob("*.jpg"))


def test_screenshot_filename_is_detected_without_exiftool(tmp_path):
    source = tmp_path / "螢幕快照 2026-07-20.png"
    Image.new("RGB", (900, 600), "white").save(source)

    features = PhotoPreprocessor().analyze(source)

    assert features.screenshot_likelihood >= 0.8


def test_scan_keeps_orientation_and_software_without_copying_author(tmp_path):
    import json

    path = tmp_path / "capture.jpg"
    with Image.new("RGB", (120, 80), "white") as source:
        exif = source.getexif()
        exif[274] = 6
        exif[305] = "Screenshot"
        exif[315] = "private photographer"
        source.save(path, exif=exif)
    before = path.read_bytes()
    result = PhotoPreprocessor().analyze(path, include_local_features=False)
    saved = json.loads(result.exif_json)
    assert saved["Orientation"] == "6" and saved["Software"] == "Screenshot"
    assert "Artist" not in saved
    assert path.read_bytes() == before


def test_invalid_original_date_uses_only_fallback_offset_and_fraction():
    from inktime.app.domain.photos.preprocessing import _capture_time

    tags = {
        "DateTimeOriginal": "2026:02:30 01:00:00", "OffsetTimeOriginal": "-06:00",
        "SubsecTimeOriginal": "1", "DateTime": "2026:03:01 00:01:02",
        "OffsetTime": "+08:00", "SubSecTime": "045",
    }
    assert _capture_time(tags) == ("2026-03-01T00:01:02.045000+08:00", "valid")
    tags["DateTimeOriginal"] = "2026:02:28 23:59:00"
    assert _capture_time(tags) == ("2026-02-28T23:59:00.100000-06:00", "valid")
    assert _capture_time({"DateTimeOriginal": "invalid"}) == (None, "invalid")
    assert _capture_time({}) == (None, "missing")
