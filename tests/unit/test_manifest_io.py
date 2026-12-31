import pytest

from inktime.app.domain.rendering.manifest_io import MAX_MANIFEST_BYTES, read_release_manifest


def test_release_manifest_requires_bounded_regular_object(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_bytes(b"{}")
    assert read_release_manifest(path) == {}
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(ValueError):
        read_release_manifest(link)
    for payload in (b"[]", b"{}" + b" " * MAX_MANIFEST_BYTES):
        path.write_bytes(payload)
        with pytest.raises(ValueError):
            read_release_manifest(path)
