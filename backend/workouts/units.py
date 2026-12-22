"""
Guards for what Garmin returns about a gym session
==================================================
1. Pounds labelled as kilograms. Since mid December 2026 the watch gives back the pound
   number with a kilogram label: a 95 lb bench press arrives as 95000 g (it used to be 43091 g),
   and the saved workout as 94.999 kg. Converting it again multiplied every weight by 2.2.
   Real pounds in grams are never a whole number of half kilos, so a session where ALL the
   weights are is suspicious; his own previous weights then say which reading is right.
2. One-leg exercises counted with both legs: 8 + 8 was logged as 16. One number is kept, the
   reps of each leg.
3. A weight far above anything he has done lately is a recording error, not progress.
"""

import re
from datetime import date, datetime
from math import log
from typing import Any, Dict, List, Optional, Sequence, Tuple

GRAMS_PER_LB = 453.59237
SEEN_SINCE = date(2026, 12, 14)  # with no history to compare, whole half-kilos from here on are pounds
MIN_BOTH_LEGS = 14               # nobody plans 14+ per leg here: that is both legs added up
SLIP_RATIO = 1.7
_ONE_LEG = re.compile(r"LUNGE|STEP_CLIMB|STEP_UP|SPLIT_SQUAT")


def pounds_not_grams(raw_weights: Sequence[float], refs: Sequence[Tuple[float, float]], day: Optional[date] = None) -> bool:
    """
    True when the weights are the pound number x1000 instead of grams.
    refs: (heaviest raw weight today, his usual weight in lb) of the exercises with history.
    """
    raw = [float(w) for w in raw_weights if w and w > 0]
    if not raw or any(abs(w / 500 - round(w / 500)) > 1e-6 for w in raw):
        return False
    votes = 0
    for grams, usual in refs:
        if grams > 0 and usual > 0:
            votes += 1 if abs(log(grams / 1000 / usual)) < abs(log(grams / GRAMS_PER_LB / usual)) else -1
    if votes:
        return votes > 0
    return bool(day and day >= SEEN_SINCE)


def usual_weights(db, names: Sequence[str], before: datetime, sessions: int = 3) -> Dict[str, float]:
    """Median of the best weight (lb) in the last sessions of each exercise, in one query."""
    from ..database.models import Activity, Exercise, StrengthExercise, StrengthWorkout

    rows = (
        db.query(Exercise.name, StrengthExercise.best_weight_kg)
        .join(StrengthExercise, StrengthExercise.exercise_id == Exercise.id)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(Exercise.name.in_(list(names)), Activity.start_time_local < before, StrengthExercise.best_weight_kg > 0)
        .order_by(Activity.start_time_local.desc())
        .all()
    )
    found: Dict[str, List[float]] = {}
    for name, w in rows:
        if len(found.setdefault(name, [])) < sessions:
            found[name].append(float(w))
    return {k: sorted(v)[len(v) // 2] for k, v in found.items()}


def _is_mislabelled(step: Dict[str, Any]) -> bool:
    """54.998 'kilogram' = the 55 of a pound step cut by the watch (real kilos come back as 20.0)."""
    v = step.get("weightValue")
    if v is None or (step.get("weightUnit") or {}).get("unitKey") != "kilogram":
        return False
    return 0.0005 < round(float(v) * 2) / 2 - float(v) < 0.01


def relabel_pounds(steps: List[Dict[str, Any]], pound_unit: Dict[str, Any]) -> int:
    """The steps of ONE saved workout: gives the pound numbers their label back."""
    if not any(_is_mislabelled(s) for s in steps):
        return 0
    n = 0
    for s in steps:
        if s.get("weightValue") is not None and (s.get("weightUnit") or {}).get("unitKey") == "kilogram":
            s["weightValue"] = round(float(s["weightValue"]) * 2) / 2
            s["weightUnit"] = dict(pound_unit)
            n += 1
    return n


def one_leg(name: Optional[str]) -> bool:
    return bool(_ONE_LEG.search((name or "").upper()))


def reps_per_leg(name: Optional[str], reps: int) -> int:
    return (reps + 1) // 2 if reps >= MIN_BOTH_LEGS and one_leg(name) else reps


def weight_slips(best_weights: Sequence[float]) -> int:
    """
    best_weights: most recent first. How many of the latest sessions are impossible jumps over
    the ones before them (needs three earlier sessions to compare).
    """
    w = [float(x or 0) for x in best_weights]
    for n in range(min(3, len(w) - 3), 0, -1):
        before = [x for x in w[n:n + 6] if x > 0]
        if len(before) >= 3 and all(x > max(before) * SLIP_RATIO for x in w[:n]):
            return n
    return 0
