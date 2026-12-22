"""
Assisted exercises (assisted dips / pull-ups on the machine)
============================================================
The machine takes weight off: 60 lb of assistance is NOT 60 lb lifted. The sets stay
as bodyweight (reps only, progression by reps) and the assistance is kept here per
exercise key, shown on the plan and on the watch note: {exercise_key: lb of assistance}.
"""

import json
from typing import Any, Dict

from sqlalchemy.orm import Session

from ..database.memo import setting
from ..database.models import AppMeta

ASSIST_KEY = "assisted_exercises"


def as_bodyweight(summary: Dict[str, Any]) -> Dict[str, Any]:
    """A session of an assisted exercise as the engine must see it: the weight is the assistance, not
    load, so progress is by reps only (a reps-only plan, like any bodyweight exercise)."""
    out = dict(summary)
    out["weight"] = 0.0
    out["volume"] = 0.0
    out["sets"] = [{**s, "weight": 0.0} for s in summary.get("sets") or []]
    return out


def get_assist(db: Session) -> Dict[str, float]:
    row = setting(db, ASSIST_KEY)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    return {str(k).upper(): float(v) for k, v in data.items() if isinstance(data, dict) and float(v or 0) > 0}


def set_assist(db: Session, exercise_key: str, lb: float) -> Dict[str, float]:
    """lb of assistance for that exercise (0 = none, back to plain bodyweight)."""
    data = get_assist(db)
    key = exercise_key.strip().upper()
    if lb and lb > 0:
        data[key] = round(float(lb), 1)
    else:
        data.pop(key, None)
    row = db.get(AppMeta, ASSIST_KEY)
    if row is None:
        db.add(AppMeta(key=ASSIST_KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)
    db.commit()
    return data
