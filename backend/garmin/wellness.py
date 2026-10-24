"""
Daily recovery data from Garmin
===============================
Training Readiness (score, level, recovery time), sleep, HRV and resting HR
for the last few days, saved in daily_wellness on every sync. Each source is
optional: a watch without HRV or a failed request just leaves that field empty.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from ..database.models import DailyWellness

logger = logging.getLogger("garmin.wellness")


def _get(d: Any, *path, default=None):
    for p in path:
        if isinstance(d, dict):
            d = d.get(p)
        elif isinstance(d, list) and isinstance(p, int) and len(d) > p:
            d = d[p]
        else:
            return default
    return default if d is None else d


def _int(v) -> Optional[int]:
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _float(v) -> Optional[float]:
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def _parse_ts(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")[:19])
    except ValueError:
        return None


def readiness_fields(raw: Any) -> Dict[str, Any]:
    """get_training_readiness returns a list (several readings a day): keep the latest."""
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else []
    items = [i for i in items if isinstance(i, dict) and i.get("score") is not None]
    if not items:
        return {}
    latest = max(items, key=lambda i: str(i.get("timestampLocal") or i.get("timestamp") or ""))
    return {
        "readiness_score": _int(latest.get("score")),
        "readiness_level": (latest.get("level") or None),
        "readiness_feedback": (latest.get("feedbackShort") or latest.get("feedbackLong") or None),
        "recovery_minutes": _int(latest.get("recoveryTime")),
        "readiness_at": _parse_ts(latest.get("timestampLocal") or latest.get("timestamp")),
        "sleep_score": _int(latest.get("sleepScore")),
    }


def sleep_fields(raw: Any) -> Dict[str, Any]:
    dto = _get(raw, "dailySleepDTO", default={}) or {}
    return {
        "sleep_seconds": _int(dto.get("sleepTimeSeconds")),
        "sleep_score": _int(_get(dto, "sleepScores", "overall", "value")),
    }


def hrv_fields(raw: Any) -> Dict[str, Any]:
    summary = _get(raw, "hrvSummary", default={}) or {}
    return {
        "hrv_last_night": _float(summary.get("lastNightAvg")),
        "hrv_weekly_avg": _float(summary.get("weeklyAvg")),
        "hrv_status": summary.get("status") or None,
    }


def fetch_day(client, day: date) -> Dict[str, Any]:
    iso = day.isoformat()
    out: Dict[str, Any] = {}
    calls = (
        ("readiness", lambda: readiness_fields(client.get_training_readiness(iso))),
        ("sleep", lambda: sleep_fields(client.get_sleep_data(iso))),
        ("hrv", lambda: hrv_fields(client.get_hrv_data(iso))),
        ("rhr", lambda: {"resting_hr": _int(_get(client.get_user_summary(iso), "restingHeartRate"))}),
    )
    for name, call in calls:
        try:
            for k, v in call().items():
                if v is not None and out.get(k) is None:
                    out[k] = v
        except Exception as e:
            logger.info(f"Wellness {name} for {iso} not available: {e}")
    return out


def sync_wellness(db: Session, client, today: date, days: int = 3) -> Dict[str, Any]:
    """Refreshes the last `days` days (today included). Returns what was stored."""
    stored = {}
    for i in range(days):
        day = today - timedelta(days=i)
        fields = fetch_day(client, day)
        if not fields:
            continue
        row = db.query(DailyWellness).filter(DailyWellness.day == day).first()
        if row is None:
            row = DailyWellness(day=day)
            db.add(row)
        for k, v in fields.items():
            setattr(row, k, v)
        stored[day.isoformat()] = fields
    db.commit()
    return stored


def latest_wellness(db: Session, target: date) -> Optional[DailyWellness]:
    """Most recent reading on/before `target` (at most 1 day old)."""
    return (
        db.query(DailyWellness)
        .filter(DailyWellness.day <= target, DailyWellness.day >= target - timedelta(days=1))
        .order_by(DailyWellness.day.desc())
        .first()
    )


def wellness_dict(w: Optional[DailyWellness]) -> Optional[Dict[str, Any]]:
    if w is None:
        return None
    return {
        "day": w.day.isoformat(),
        "readiness_score": w.readiness_score,
        "readiness_level": w.readiness_level,
        "readiness_feedback": w.readiness_feedback,
        "recovery_hours": round(w.recovery_minutes / 60) if w.recovery_minutes is not None else None,
        "sleep_score": w.sleep_score,
        "sleep_hours": round(w.sleep_seconds / 3600, 1) if w.sleep_seconds else None,
        "hrv_last_night": w.hrv_last_night,
        "hrv_weekly_avg": w.hrv_weekly_avg,
        "hrv_status": w.hrv_status,
        "resting_hr": w.resting_hr,
    }
