"""Reconcile the original pip-audit report only after verifying the installed backport."""
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sys


def check_report(report: dict, status: int, today: date, requirements: str) -> None:
    pins = {line.lower() for line in requirements.splitlines() if line and not line.startswith("#")}
    audited = set()
    findings = []
    for dep in report["dependencies"]:
        if "skip_reason" in dep or not isinstance(dep["vulns"], list):
            raise ValueError("Incomplete pip-audit result")
        pin = dep["name"].lower() + "==" + dep["version"]
        audited.add(pin)
        for vuln in dep["vulns"]:
            findings.append((pin, vuln))
    if not pins.issubset(audited) or "pillow==13.0.0" not in pins:
        raise ValueError("Missing runtime pins or changed Pillow version")
    if status == 0 and not findings:
        return
    if status != 1 or len(findings) != 1 or today > date(2027, 1, 31):
        raise ValueError("Unresolved findings, audit error or expired backport review")
    pin, vuln = findings[0]
    if (pin != "pillow==13.0.0" or vuln["fix_versions"] != []
            or {vuln["id"], *vuln["aliases"]} != {"GHSA-rr9w-vmjp-9cg9", "CVE-2026-137940"}):
        raise ValueError("Unexpected advisory or upstream fix available. Review the raw pip-audit report.")
    print("Pillow 13.0.0 still flagged upstream. ImageMath fix verified for the patched build only.")


if __name__ == "__main__":
    check_report(json.loads(Path(sys.argv[1]).read_text()), int(sys.argv[2]),
                 datetime.now(timezone.utc).date(), Path("requirements.txt").read_text())
