"""Install the rebuilt extension, keeping the installed Pillow RECORD accurate."""
import base64
import csv
import hashlib
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
import shutil
import sys


def install(binary: Path) -> None:
    package = distribution("pillow")
    spec = find_spec("PIL._imagingmath")
    if package.version != "13.0.0" or not spec or not spec.origin:
        raise RuntimeError("Review or remove the Pillow 13.0.0 backport")
    target = Path(spec.origin)
    record, = [p.locate() for p in package.files or [] if p.name == "RECORD"]
    with record.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    row, = [r for r in rows if r[0] == "PIL/" + target.name]
    data = binary.read_bytes()
    shutil.copyfile(binary, target)
    if data != target.read_bytes():
        raise RuntimeError("ImageMath install mismatch")
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    row[1:] = ["sha256=" + digest, str(len(data))]
    with record.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(rows)


if __name__ == "__main__":
    install(Path(sys.argv[1]))
