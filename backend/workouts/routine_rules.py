"""
Fixed Routine Rules
===================
Exercises the user decided not to do on a given gym day, every week, until
they change it (e.g. squat only on leg day and lunges only on glute day while
running distances go up). Stored in app_meta as {split: [exercise_key, ...]}.

Unlike the day-to-day removals (tired, injured, an edit before sending), these
are permanent: today's plan leaves them out and every Garmin push removes them.
"""

import json
from typing import Dict, List

from sqlalchemy.orm import Session

from ..database.memo import setting
from ..database.models import AppMeta

EXCLUDES_KEY = "routine_excludes"


def get_excludes(db: Session) -> Dict[str, List[str]]:
    row = setting(db, EXCLUDES_KEY)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    return {k: [str(x).upper() for x in v] for k, v in data.items() if isinstance(v, list)}


def excluded_for(db: Session, split: str) -> List[str]:
    """Exercises dropped for good from this day; a combined day (chest+back) leaves out those of each part."""
    from .naming import parts_of

    data = get_excludes(db)
    out: List[str] = []
    for p in parts_of(split) or [split]:
        out += [k for k in data.get(p, []) if k not in out]
    return out


def set_excludes(db: Session, split: str, exercise_keys: List[str]) -> Dict[str, List[str]]:
    data = get_excludes(db)
    keys = sorted({k.strip().upper() for k in exercise_keys if k and k.strip()})
    if keys:
        data[split] = keys
    else:
        data.pop(split, None)
    row = db.get(AppMeta, EXCLUDES_KEY)
    if row is None:
        db.add(AppMeta(key=EXCLUDES_KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)
    db.commit()
    return data
