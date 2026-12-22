"""
How he feels today: sick or sore
================================
One tap in the app, and both planners listen:

* sick  -> the day is off (no gym, no run), it doesn't count as a skipped session, and the two
           days after it start easier.
* sore  -> the day counts as tired: lighter loads and a shorter, easier run.

Stored in app_meta as {date: status}; only the last weeks are kept.
"""

import json
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.memo import setting
from ..database.models import AppMeta

KEY = "day_status"
STATUSES = ("sick", "sore")
KEEP_DAYS = 60
AFTER_SICK_DAYS = 2


def get_all(db: Session) -> Dict[str, str]:
    row = setting(db, KEY)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    return {k: v for k, v in data.items() if v in STATUSES} if isinstance(data, dict) else {}


def set_status(db: Session, day: date, status: Optional[str]) -> Dict[str, str]:
    if status is not None and status not in STATUSES:
        raise ValueError(f"Unknown status '{status}'")
    data = {k: v for k, v in get_all(db).items() if k >= (day - timedelta(days=KEEP_DAYS)).isoformat()}
    if status:
        data[day.isoformat()] = status
    else:
        data.pop(day.isoformat(), None)
    row = db.get(AppMeta, KEY)
    if row is None:
        db.add(AppMeta(key=KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)
    db.commit()
    return data


def status_on(db: Session, day: date) -> Optional[str]:
    return get_all(db).get(day.isoformat())


def sick_days(db: Session) -> List[date]:
    return [date.fromisoformat(k) for k, v in get_all(db).items() if v == "sick"]


def felt_points(db: Session, day: date) -> Tuple[int, Optional[str]]:
    """Fatigue points of what he said about `day` (and of having been sick just before)."""
    data = get_all(db)
    if data.get(day.isoformat()) == "sick":
        return 4, "you're sick today"
    if any(data.get((day - timedelta(days=i)).isoformat()) == "sick" for i in range(1, AFTER_SICK_DAYS + 1)):
        return 2, "just getting over being sick"
    if data.get(day.isoformat()) == "sore":
        return 2, "you feel sore today"
    return 0, None
