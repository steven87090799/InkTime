"""Attest exact Debian packages and the source-verified SQLite backport from this image's raw report.

Trivy 0.60 treats a missing Trixie FixedVersion as affected regardless of
installed version. Signed Debian snapshots supply the reviewed fixes.
This is fixed-version evidence, not an exploitability or non-root waiver.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote


# Exact binary AND source versions reviewed against the signed 20261012
# amd64/arm64 Packages metadata and Debian's CVE pages. New versions require
# another review; they are deliberately not accepted by a >= comparison.
UTIL_PACKAGES = {
    name: "2.42.4-1" for name in (
        "libblkid1", "liblastlog2-2", "libmount1", "libsmartcols1",
        "libuuid1", "mount", "util-linux",
    )
} | {"bsdutils": "1:2.42.4-1", "login": "1:4.16.0-2+really2.42.4-1"}
# DSA-6682-1: binary and source versions verified for amd64 and arm64
# in the signed trixie-security snapshot 20261225T000000Z.
OPENSSL_CVES = {"CVE-2026-107494", "CVE-2026-124709"}
OPENSSL_FIXED_VERSION = "3.5.10-1~deb13u1"
OPENSSL_PACKAGES = {
    name: OPENSSL_FIXED_VERSION for name in ("libssl3t64", "openssl", "openssl-provider-legacy")
}
SQLITE_BACKPORT = "3.55.0-0inktime1"
SQLITE_CVES = {
    "CVE-2026-119373", "CVE-2026-119374", "CVE-2026-119379",
    "CVE-2026-119586", "CVE-2026-154739", "CVE-2026-154740", "CVE-2026-159452",
}
SID_FIXES = {
    "CVE-2026-146838": ("glibc", "2.44-6", {
        name: "2.44-6" for name in ("libc6", "libc-bin", "libc-gconv-modules-extra")
    }),
    "CVE-2026-91094": ("dpkg", "1.23.12", {"dpkg": "1.23.12"}),
}
FIXES = {
    **SID_FIXES,
    **{code: ("openssl", OPENSSL_FIXED_VERSION, OPENSSL_PACKAGES) for code in OPENSSL_CVES},
    **{code: ("util-linux", "2.42.4-1", UTIL_PACKAGES) for code in (
        "CVE-2026-76642", "CVE-2026-78408", "CVE-2026-78409", "CVE-2026-78410",
    )},
    "CVE-2026-54369": ("acl", "2.4.0-1", {"libacl1": "2.4.0-1"}),
    "CVE-2025-69720": ("ncurses", "6.6+20260608-2", {
        name: "6.6+20260608-2" for name in ("ncurses-base", "ncurses-bin", "libtinfo6", "libncursesw6")
    }),
    "CVE-2026-9538": ("perl", "5.42.3-1", {"perl-base": "5.42.3-1"}),
    "CVE-2026-16742": ("systemd", "262-1", {"libsystemd0": "262-1", "libudev1": "262-1"}),
    # The Debian tracker still says unfixed. This independent upstream-fixed
    # claim is limited to the exact reviewed Debian source/binary version.
    # See debian_sqlite_evidence.json; old 3.53.4 and future builds stay visible.
    "CVE-2026-119373": ("sqlite3", "3.54.1-1", {"libsqlite3-0": "3.54.1-1"}),
    # Debian's tracker identifies 3.54.1-1 as fixed for these two findings.
    **{code: ("sqlite3", "3.54.1-1", {"libsqlite3-0": "3.54.1-1"}) for code in (
        "CVE-2026-119374", "CVE-2026-119379",
    )},
    "CVE-2026-76844": ("zlib", "1:1.3.dfsg+really1.3.2-4", {"zlib1g": "1:1.3.dfsg+really1.3.2-4"}),
}


def _version(package: dict, prefix: str = "") -> str:
    value = str(package.get(prefix + "Version") or "")
    release = package.get(prefix + "Release")
    epoch = package.get(prefix + "Epoch")
    if release:
        value += "-" + str(release)
    if epoch:
        value = str(epoch) + ":" + value
    return value


def build_vex(report: dict, image_id: str) -> dict:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Invalid immutable image ID")
    metadata = report.get("Metadata") or {}
    operating_system = metadata.get("OS") or {}
    if (report.get("SchemaVersion") != 2 or metadata.get("ImageID") != image_id
            or operating_system.get("Family") != "debian"
            or not re.fullmatch(r"13(?:\.\d+)*", str(operating_system.get("Name")))
            or not isinstance(report.get("Results"), list)):
        raise ValueError("Raw scan must identify the exact Debian 13 image")
    products: dict[tuple[str, str], set[str]] = {}
    for result in report["Results"]:
        if result.get("Class") != "os-pkgs" or result.get("Type") != "debian":
            continue
        packages = {pkg["ID"]: pkg for pkg in result.get("Packages", []) if pkg.get("ID")}
        for finding in result.get("Vulnerabilities", []):
            code = finding.get("VulnerabilityID")
            if code in SQLITE_CVES and finding.get("InstalledVersion") == SQLITE_BACKPORT:
                source_name, source_version, binaries = "sqlite3", SQLITE_BACKPORT, {"libsqlite3-0": SQLITE_BACKPORT}
            elif code in FIXES:
                source_name, source_version, binaries = FIXES[code]
            else:
                continue
            package = packages.get(finding.get("PkgID"), {})
            name = finding.get("PkgName")
            approved = binaries.get(name)
            if (not approved or finding.get("InstalledVersion") != approved
                    or package.get("Name") != name or _version(package) != approved
                    or package.get("SrcName") != source_name or _version(package, "Src") != source_version):
                continue
            purl = (finding.get("PkgIdentifier") or {}).get("PURL", "")
            body, _, query = purl.partition("?")
            qualifiers = parse_qs(query, strict_parsing=True)
            epoch, _, binary_version = approved.partition(":")
            if not binary_version:
                epoch, binary_version = "0", approved
            if (unquote(body) != f"pkg:deb/debian/{name}@{binary_version}"
                    or qualifiers.get("arch") != [package.get("Arch")]
                    or package.get("Arch") not in ({"all"} if name == "ncurses-base" else {"amd64", "arm64"})
                    or qualifiers.get("distro") != ["debian-" + str(operating_system["Name"])]
                    or qualifiers.get("epoch", ["0"]) != [epoch]):
                continue
            products.setdefault((code, source_version), set()).add(purl)
    statements = [{
        "vulnerability": {"name": code},
        "products": [{"@id": purl} for purl in sorted(purls)],
        "status": "fixed",
        "status_notes": (
            f"Exact InkTime SQLite {SQLITE_BACKPORT} source/binary; image {image_id}. "
            "SQLite 3.55.0 with upstream FTS5 commits 2e21a28e8d6f579abceae3e995797a866e83356e "
            "2f98790dd224128726c92a5771334d50fbab5f3a and fce5d43893053024c604670a0d84c45a373bff37. Source and patched files verified "
            "by scripts/ci/native/build.sh. This is a local build, not a Debian vendor fix."
            if version == SQLITE_BACKPORT else
            f"Signed Debian sid 20261225T000000Z source/binary {version}; image {image_id}. "
            f"Vendor evidence: https://security-tracker.debian.org/tracker/{code}"
            if code in SID_FIXES else
            f"Exact Debian 20261103T023120Z sqlite3 3.54.1-1 source/binary; image {image_id}. "
            "Upstream FTS5 allocation/cast fix verified in the Debian source archive; "
            "Debian tracker still lists unfixed and is not the basis of this statement. "
            "Evidence: scripts/ci/debian_sqlite_evidence.json; upstream "
            "https://github.com/sqlite/sqlite/commit/e1c9934f9f11a499029abb020ea715a08970da80"
            if code == "CVE-2026-119373" else
            f"Exact Debian 20261103T023120Z sqlite3 3.54.1-1 source/binary; image {image_id}. "
            "Debian fixed-version evidence reviewed 2026-11-08: "
            f"https://security-tracker.debian.org/tracker/{code}; "
            "https://bugs.debian.org/1152790"
            if code in {"CVE-2026-119374", "CVE-2026-119379"} else
            f"Exact Debian 20261225T000000Z sid zlib 1:1.3.dfsg+really1.3.2-4 source/binary; image {image_id}. "
            "Vendor fix: https://bugs.debian.org/1153063; "
            "https://security-tracker.debian.org/tracker/CVE-2026-76844"
            if code == "CVE-2026-76844" else
            f"Exact signed Debian trixie-security 20261225T000000Z OpenSSL {OPENSSL_FIXED_VERSION} "
            f"source/binary versions; image {image_id}. "
            "Vendor fix: https://security-tracker.debian.org/tracker/DSA-6682-1; "
            f"https://security-tracker.debian.org/tracker/{code}"
            if code in OPENSSL_CVES else
            f"Exact signed Debian 20261012 snapshot binary/source versions; image {image_id}. "
            f"Vendor evidence: https://security-tracker.debian.org/tracker/{code}"
        ),
    } for (code, version), purls in sorted(products.items())]
    identity = hashlib.sha256(json.dumps([image_id, statements], sort_keys=True).encode()).hexdigest()
    return {
        "@context": "https://openvex.dev/ns/v0.2.0",
        "@id": "https://github.com/steven87090799/InkTime/vex/" + identity,
        "author": "https://github.com/steven87090799/InkTime",
        "timestamp": datetime.now(timezone.utc).isoformat(), "version": 1,
        "statements": statements,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--image-id", required=True)
    args = parser.parse_args()
    document = build_vex(json.loads(args.report.read_text(encoding="utf-8")), args.image_id)
    args.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"vendor_fixed_cves": len(document["statements"]),
                      "image_id": args.image_id, "evidence": str(args.output)}))
    return 0 if document["statements"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
