"""
Daily recovery data from Garmin
===============================
Training Readiness (score, level, recovery time), sleep, HRV and resting HR
for the last few days, saved in daily_wellness on every sync. Each source is
optional: a watch without HRV or a failed request just leaves that field empty.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..database.memo import memoized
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
    recovery = _int(latest.get("recoveryTime"))
    # Garmin keeps the last value after the recovery clock drains: REACHED_ZERO means fully recovered
    if str(latest.get("recoveryTimeChangePhrase") or "").upper() == "REACHED_ZERO":
        recovery = 0
    return {
        "readiness_score": _int(latest.get("score")),
        "readiness_level": (latest.get("level") or None),
        "readiness_feedback": (latest.get("feedbackShort") or latest.get("feedbackLong") or None),
        "recovery_minutes": recovery,
        # acute:chronic load of ALL activities (gym included), as Garmin rates it
        "acwr_percent": _int(latest.get("acwrFactorPercent")),
        "acwr_feedback": (latest.get("acwrFactorFeedback") or None),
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


def summary_fields(raw: Any) -> Dict[str, Any]:
    """Daily summary: resting HR (+ 7-day average), Body Battery and all-day stress."""
    raw = raw if isinstance(raw, dict) else {}
    stress = _int(raw.get("averageStressLevel"))
    return {
        "resting_hr": _int(raw.get("restingHeartRate")),
        "resting_hr_7d": _int(raw.get("lastSevenDaysAvgRestingHeartRate")),
        "body_battery_wake": _int(raw.get("bodyBatteryAtWakeTime")),
        "body_battery_high": _int(raw.get("bodyBatteryHighestValue")),
        "stress_avg": stress if stress is not None and stress >= 0 else None,  # -1/-2 = not enough data
    }


def fetch_day(client, day: date) -> Dict[str, Any]:
    iso = day.isoformat()
    out: Dict[str, Any] = {}
    calls = (
        ("readiness", lambda: readiness_fields(client.get_training_readiness(iso))),
        ("sleep", lambda: sleep_fields(client.get_sleep_data(iso))),
        ("hrv", lambda: hrv_fields(client.get_hrv_data(iso))),
        ("summary", lambda: summary_fields(client.get_user_summary(iso))),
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


@memoized
def _all_rows(db: Session) -> List[DailyWellness]:
    return db.query(DailyWellness).order_by(DailyWellness.day.desc()).all()


def _rows_between(db: Session, start: date, end: date) -> List[DailyWellness]:
    """Readings of [start, end], newest first."""
    if "memo" in db.info:  # many days are going to be asked for: one query for all of them
        return [r for r in _all_rows(db) if start <= r.day <= end]
    return (db.query(DailyWellness).filter(DailyWellness.day >= start, DailyWellness.day <= end)
            .order_by(DailyWellness.day.desc()).all())


def latest_wellness(db: Session, target: date) -> Optional[DailyWellness]:
    """
    Most recent reading on/before `target` (at most 1 day old). A row for `target` that was saved
    before he woke up (late-night sync: no readiness, no sleep yet) loses to the full row of the day before.
    """
    rows = _rows_between(db, target - timedelta(days=1), target)
    for r in rows:
        if r.readiness_score is not None or r.sleep_seconds or r.sleep_score is not None:
            return r
    return rows[0] if rows else None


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
        "resting_hr_7d": w.resting_hr_7d,
        "body_battery_wake": w.body_battery_wake,
        "body_battery_high": w.body_battery_high,
        "stress_avg": w.stress_avg,
        "acwr_percent": w.acwr_percent,
        "acwr_feedback": w.acwr_feedback,
    }


BASELINE_DAYS = 30


@memoized
def wellness_context(db: Session, target: date) -> Optional[Dict[str, Any]]:
    """Latest reading + the runner's own 30-day baselines (so 'low' means low FOR HIM)."""
    from ..analytics.day_status import felt_points

    felt = felt_points(db, target)
    w = latest_wellness(db, target)
    if w is None and felt[0]:
        w = DailyWellness(day=target)  # nothing from the watch, but he said how he feels
    out = wellness_dict(w)
    if out is None:
        return None
    out["felt"] = {"points": felt[0], "note": felt[1]} if felt[0] else None
    rows = _rows_between(db, w.day - timedelta(days=BASELINE_DAYS), w.day - timedelta(days=1))

    def base(attr: str) -> Optional[float]:
        vals = sorted(getattr(r, attr) for r in rows if getattr(r, attr) is not None)
        return float(vals[len(vals) // 2]) if len(vals) >= 5 else None

    # the last 4 days (this one included, newest first): one bad night is noise, several in a row is a trend
    recent_rows = sorted([r for r in rows if r.day >= w.day - timedelta(days=3)] + [w], key=lambda r: r.day, reverse=True)
    out["recent"] = [
        {
            "day": r.day.isoformat(),
            "sleep_hours": round(r.sleep_seconds / 3600, 1) if r.sleep_seconds else None,
            "sleep_score": r.sleep_score,
            "hrv_last_night": r.hrv_last_night,
            "resting_hr": r.resting_hr,
            "body_battery_wake": r.body_battery_wake,
            "readiness_score": r.readiness_score,
        }
        for r in recent_rows
    ]
    out["baseline"] = {
        "resting_hr": base("resting_hr"),
        "hrv_last_night": base("hrv_last_night"),
        "stress_avg": base("stress_avg"),
        "body_battery_wake": base("body_battery_wake"),
        "sleep_seconds": base("sleep_seconds"),
    }
    return out
