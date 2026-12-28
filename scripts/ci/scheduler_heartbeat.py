"""Wall-clock freshness for isolated scheduler smoke checks."""
from datetime import datetime, timezone

# The service writes every five minutes. Allow a full cycle plus one
# scheduler tick of slack, while still requiring a fresh post-start stamp.
SCHEDULER_WAIT_SECONDS = 5 * 60 + 60


def fresh_scheduler(detail: dict, started: datetime) -> bool:
    value = detail.get("service_heartbeats", {}).get("scheduler")
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None or stamp <= started:
        return False
    return 0 <= (datetime.now(timezone.utc) - stamp).total_seconds() <= 90
