from datetime import date

import pytest

from scripts.ci.native.check_audit import check_report


TODAY = date(2026, 12, 28)
PINS = "Pillow==13.0.0\nFlask==3.1.3"


def _audit():
    return {"dependencies": [
        {"name": "pillow", "version": "13.0.0", "vulns": [
            {"id": "GHSA-rr9w-vmjp-9cg9", "aliases": ["CVE-2026-137940"], "fix_versions": []}
        ]},
        {"name": "flask", "version": "3.1.3", "vulns": []},
    ]}


def test_only_one_exact_pillow_backport_is_reconciled():
    report = _audit()
    check_report(report, 1, TODAY, PINS)
    report["dependencies"][0]["vulns"] = []
    check_report(report, 0, TODAY, PINS)
    with pytest.raises(ValueError):
        check_report(report, 1, TODAY, PINS)


@pytest.mark.parametrize("change", [
    "skip", "missing", "version", "dependency", "other", "alias", "fixed", "expired", "status",
])
def test_unverified_findings_block_the_audit(change):
    report = _audit()
    pillow, flask = report["dependencies"]
    vuln = pillow["vulns"][0]
    if change == "skip":
        flask["skip_reason"] = "unavailable"
    if change == "missing":
        report["dependencies"].pop()
    if change == "version":
        pillow["version"] = "12.0.0"
    if change == "dependency":
        flask["vulns"] = [pillow["vulns"].pop()]
    if change == "other":
        flask["vulns"] = [{"id": "CVE-2099-12345"}]
    if change == "alias":
        vuln["aliases"].append("CVE-2099-12345")
    if change == "fixed":
        vuln["fix_versions"].append("13.1.0")
    with pytest.raises(ValueError):
        check_report(report, 2 if change == "status" else 1,
                     date(2027, 2, 1) if change == "expired" else TODAY, PINS)
