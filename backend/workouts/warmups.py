"""
Warm-up Sets
============
By default the warm-ups of an exercise follow the day's working weight (a ramp
that never reaches it), keeping the number of sets and reps built in Garmin.

When the user edits them in the app (other weights or reps, more, fewer or
none) that choice is stored in app_meta and used on every following push,
scaled if the working weight changes. Layout:
{split: {exercise_key: {"working": 260, "sets": [{"weight": 135, "reps": 10}]}}}
"""

import json
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..database.models import AppMeta
from .naming import parts_of

RULES_KEY = "warmup_rules"
MAX_WARMUPS = 8
RAMPS = {1: [0.5], 2: [0.4, 0.65], 3: [0.4, 0.55, 0.75]}


def ramp(n: int) -> List[float]:
    """Share of the working weight for each of n warm-up sets."""
    if n <= 0:
        return []
    return RAMPS.get(n) or [0.4 + 0.4 * i / (n - 1) for i in range(n)]


def ramp_weight(pct: float, working: float, inc: float, min_w: float = 0.0) -> float:
    """pct of the working weight in whole plate steps (counted from the empty bar), always below it."""
    base = min_w if 0 < min_w < working else 0.0
    w = base + round((pct * working - base) / inc) * inc
    w = max(w, min_w or inc)
    if w >= working:
        w = max(working - inc, min_w)
    return round(min(w, working), 1)


def clean_sets(rows: Any) -> List[Dict[str, float]]:
    """What the app sends, made safe: [{weight (lb, 0 = none), reps}]."""
    out = []
    for r in (rows or [])[:MAX_WARMUPS]:
        try:
            weight = max(0.0, min(float(r.get("weight") or 0.0), 2000.0))
            reps = max(1, min(int(float(r.get("reps") or 10)), 100))
        except (TypeError, ValueError, AttributeError):
            continue
        out.append({"weight": round(weight, 1), "reps": reps})
    return out


def _all(db: Session) -> Dict[str, Any]:
    row = db.get(AppMeta, RULES_KEY)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def rules_for(db: Session, split: str) -> Dict[str, Dict[str, Any]]:
    """Saved warm-ups of a gym day; a combined day (chest+back) uses those of each of its splits."""
    data = _all(db)
    out: Dict[str, Dict[str, Any]] = {}
    for p in parts_of(split) or [split]:
        out.update(data.get(p) or {})
    return out


def save_rules(db: Session, split: str, edits: Dict[str, Optional[list]], working: Dict[str, float]) -> None:
    """edits: {exercise_key: rows} to remember them, {exercise_key: None} to go back to automatic."""
    if not edits:
        return
    data = _all(db)
    mine = dict(data.get(split) or {})
    for key, rows in edits.items():
        if rows is None:
            mine.pop(key, None)
        else:
            mine[key] = {"working": working.get(key) or 0.0, "sets": clean_sets(rows)}
    data[split] = mine
    row = db.get(AppMeta, RULES_KEY)
    if row is None:
        db.add(AppMeta(key=RULES_KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)
    db.commit()


def sets_for_today(rule: Dict[str, Any], working: float) -> List[Dict[str, float]]:
    """The saved warm-ups, exactly as typed at the same working weight, scaled (5 lb steps) at another."""
    saved = clean_sets(rule.get("sets"))
    then = float(rule.get("working") or 0.0)
    if then <= 0 or working <= 0 or abs(working - then) < 0.01:
        return saved
    return [{"weight": ramp_weight(s["weight"] / then, working, 5.0) if s["weight"] > 0 else 0.0, "reps": s["reps"]}
            for s in saved]
