"""Resolve a device-day schedule without changing the frame wire contract."""
from datetime import date

from .offline_schedule import schedule_minutes, validate_offline_schedule


WEEKDAY_TIMES = "08:00,18:00,20:00,22:00"
WEEKEND_TIMES = "08:00,10:00,12:00,14:00,16:00,18:00,20:00,22:00"


def weekly_times(settings, target: date, fallback) -> list[str]:
    if not settings.get("display.weekly_schedule_enabled", True):
        return list(fallback)
    weekend = target.weekday() >= 5
    value = settings.get("display.weekend_times" if weekend else "display.weekday_times",
                         WEEKEND_TIMES if weekend else WEEKDAY_TIMES)
    return validate_offline_schedule(str(value).split(","), maximum=16, minimum_gap_minutes=30)


def validate_weekly_device(connection, maximum: int, minimum_gap: int) -> None:
    """Check effective clocks inside the same transaction as the policy or device edit."""
    import json

    policy = {row["key"]: json.loads(row["value_json"]) for row in connection.execute(
        "SELECT key,value_json FROM settings WHERE key IN "
        "('display.weekly_schedule_enabled','display.weekday_times','display.weekend_times')"
    )}
    if policy.get("display.weekly_schedule_enabled", True):
        schedules = [
            validate_offline_schedule(str(policy.get(key, default)).split(","),
                                      maximum=maximum, minimum_gap_minutes=minimum_gap)
            for key, default in (("display.weekday_times", WEEKDAY_TIMES), ("display.weekend_times", WEEKEND_TIMES))
        ]
        weekday, weekend = schedules
        for before, after in ((weekday, weekend), (weekend, weekday)):
            if 1440 - schedule_minutes(before[-1]) + schedule_minutes(after[0]) < minimum_gap:
                raise ValueError(f"DEVICE-008 平日與週末跨日排程間隔不得小於 {minimum_gap} 分鐘")
