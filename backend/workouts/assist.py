"""
Assisted exercises (assisted dips / pull-ups on the machine)
============================================================
The machine takes weight off: 60 lb of assistance is NOT 60 lb lifted. The sets stay
as bodyweight (reps only, progression by reps) and the assistance is kept here per
exercise key, shown on the plan and on the watch note: {exercise_key: lb of assistance}.
"""

import json
from typing import Dict

from sqlalchemy.orm import Session

from ..database.models import AppMeta

ASSIST_KEY = "assisted_exercises"


def get_assist(db: Session) -> Dict[str, float]:
    row = db.get(AppMeta, ASSIST_KEY)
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
