"""Print the sha256 line to pin an approved prescription in prescriptions.yaml.

    uv run python scripts/prescription_hash.py samples/prescriptions/rx-jean-dupont.pdf

Paste the printed ``sha256: ...`` under the entry. If the PDF is replaced
afterwards, that prescription is not sent until the doctor approves the new
file (prints a new hash).
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    for name in sys.argv[1:]:
        path = Path(name)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"{path.name}:\n    sha256: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
