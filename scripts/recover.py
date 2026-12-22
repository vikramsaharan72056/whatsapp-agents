"""Run one recovery sweep (abandoned messages, stuck and retryable sends).

The service already sweeps every RECOVERY_INTERVAL_SECONDS. This is for a
scheduled job instead (set RECOVERY_INTERVAL_SECONDS=0 on the service), or to
run one by hand:

    uv run python scripts/recover.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.common.logging import configure_logging
from app.config import get_settings
from app.container import build_container


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)
    counts = build_container(settings).inbox.recover()
    print(", ".join(f"{name}: {value}" for name, value in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
