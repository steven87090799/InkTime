#!/bin/sh
# Build only in a disposable Linux builder. No compiler or network in the final install.
set -eu
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
out=$(realpath -m "$2")
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"

source_tree() {
    curl --fail --location --proto '=https' --retry 4 --max-time 180 -sS "$1" -o source.tar.gz
    echo "$2  source.tar.gz" | sha256sum -c -
    tar -xzf source.tar.gz --strip-components=1
    patch --batch --forward -p1 -F0 < "$here/$3.patch"
}

case "$1" in
pillow)
    # CVE-2026-137940, C changes from
    # https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08
    source_tree https://files.pythonhosted.org/packages/ce/a4/9cc30690a394a8305e8be4c9036aa16d0dfddadd09079860b582f562496d/pillow-13.0.0.tar.gz \
        cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510 pillow
    echo 'd697d3af7939a965bd9d1d8778b4e5a65d9393cbaa9b74f8146e1f6a3de7d1dc  src/_imagingmath.c' | sha256sum -c -
    cc -O2 -Isrc -fPIC -shared -Wl,-z,relro,-z,now -fstack-protector-strong \
        -I"$(python -c 'import sysconfig; print(sysconfig.get_path("include"))')" \
        src/_imagingmath.c -lm -o "$out/_imagingmath.so"
    ;;
sqlite)
    # SQLite 3.55.0 plus the FTS5 changes from both upstream commits
    # https://github.com/sqlite/sqlite/commit/2e21a28e8d6f579abceae3e995797a866e83356e
    # https://github.com/sqlite/sqlite/commit/2f98790dd224128726c92a5771334d50fbab5f3a
    source_tree https://codeload.github.com/sqlite/sqlite/tar.gz/65ceee7c97b1ec3db2c2e76a78f3c254abc1d473 \
        52ea19ed0b7bf8db7b9423e316567475cfbc0c223a20a55fc756d88d63b6bf2b sqlite
    sha256sum -c <<'HASHES'
feec7cac35969e1614c154f71865b5206efe804c9932aa573240e16a495bd21c  ext/fts5/fts5Int.h
9179e2f6e9b2faf3466c072e9f83da0f68811a21e05fb0d503c4b617bf10eb75  ext/fts5/fts5_buffer.c
47ddfb98f4af7e8a0bd663ba202f6a1e50037813c0739e50448f87dcf9f4880f  ext/fts5/fts5_index.c
5af01ac83d1eccb04bab4713b7fbdcaebf1349f50245e9b632051defc6dcb049  ext/fts5/fts5_config.c
e73efb77ceedeecb251067e643e78bafd974f9f7e3045e2887e0061d1030cf26  ext/fts5/fts5_expr.c
HASHES
    ./configure --disable-tcl --enable-update-limit --enable-fts4 --enable-fts5
    make -j2 sqlite3.c
    lib="usr/lib/$(gcc -print-multiarch)"
    mkdir -p "pkg/$lib" pkg/DEBIAN
    # Preserve Debian's SQLite feature options and SONAME for Python and other clients.
    cc -O2 -fPIC -shared -Wl,-soname,libsqlite3.so.0,-z,relro,-z,now -fstack-protector-strong \
        -DSQLITE_SECURE_DELETE -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_FTS3 \
        -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 \
        -DSQLITE_ENABLE_RTREE -DSQLITE_SOUNDEX=1 -DSQLITE_ENABLE_UNLOCK_NOTIFY \
        -DSQLITE_ENABLE_DBSTAT_VTAB -DSQLITE_ENABLE_DBPAGE_VTAB -DSQLITE_ALLOW_ROWID_IN_VIEW \
        -DSQLITE_ENABLE_UPDATE_DELETE_LIMIT=1 -DSQLITE_ENABLE_LOAD_EXTENSION \
        -DSQLITE_LIKE_DOESNT_MATCH_BLOBS -DSQLITE_THREADSAFE=1 -DSQLITE_USE_URI=1 \
        -DSQLITE_MAX_SCHEMA_RETRY=25 -DSQLITE_ENABLE_PREUPDATE_HOOK -DSQLITE_ENABLE_SESSION \
        -DSQLITE_ENABLE_STMTVTAB -DSQLITE_STRICT_SUBTYPE=1 -DSQLITE_MAX_VARIABLE_NUMBER=250000 \
        -DSQLITE_ENABLE_MATH_FUNCTIONS sqlite3.c -lpthread -ldl -lm -o "pkg/$lib/libsqlite3.so.0"
    cat > pkg/DEBIAN/control <<CONTROL
Package: libsqlite3-0
Source: sqlite3
Version: 3.55.0-0inktime1
Architecture: $(dpkg --print-architecture)
Multi-Arch: same
Depends: libc6 (>= 2.41)
Maintainer: InkTime <inktime@users.noreply.github.com>
Description: SQLite 3.55.0 with upstream FTS5 fixes 2e21a28 and 2f98790
CONTROL
    dpkg-deb --root-owner-group --build pkg "$out/sqlite.deb"
    ;;
*) exit 2 ;;
esac
