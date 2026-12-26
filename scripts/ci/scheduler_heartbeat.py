"""Wall-clock freshness for isolated scheduler smoke checks."""
from datetime import datetime, timezone


def fresh_scheduler(detail: dict, started: datetime) -> bool:
    value = detail.get("service_heartbeats", {}).get("scheduler")
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None or stamp <= started:
        return False
    return 0 <= (datetime.now(timezone.utc) - stamp).total_seconds() <= 90
