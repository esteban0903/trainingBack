"""
The coach: upper-body reinforcement and variety, only with exercises he has already done
========================================================================================
* Refuerzo session: the upper muscles with the fewest sets this week, up to 6 exercises.
* Recovering what was left out: biceps/triceps/shoulders with no sets after an upper day are
  added to the next session (at most 2, never past 7 exercises).
* Rotation: every 4 weeks one arm/shoulder accessory changes to another one of the same muscle.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List

from sqlalchemy.orm import Session, selectinload

from ..database.models import Activity, Exercise, StrengthExercise, StrengthWorkout
from .routine_rules import get_excludes

TARGET_SETS = {"Back": 10, "Chest": 10, "Shoulders": 9, "Biceps": 6, "Triceps": 6}  # per week
ACCESSORY_GROUPS = ("Biceps", "Triceps", "Shoulders")
AVOID = {"PULL_UP", "BODY_WEIGHT_DIP"}  # never picked on its own: elbow, and the chest pain on dips
MIN_TIMES = 3          # done this often = an exercise he has the machine for
REFUERZO_SIZE = 6
MAX_MISSED = 2
MAX_DAY = 7
ROTATE_DAYS = 28


def history(db: Session, today: date) -> Dict[str, Dict[str, Any]]:
    """Every upper-body exercise done before today: group, times, last date, last sets."""
    rows = (
        db.query(StrengthExercise, Activity.start_time_local)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .options(selectinload(StrengthExercise.exercise).selectinload(Exercise.metadata_info),
                 selectinload(StrengthExercise.sets))
        .filter(Activity.start_time_local < datetime.combine(today, datetime.min.time()))
        .order_by(Activity.start_time_local.asc())
        .all()
    )
    out: Dict[str, Dict[str, Any]] = {}
    monday = today - timedelta(days=today.weekday())
    for se, when in rows:
        meta = se.exercise.metadata_info
        group = meta.muscle_group if meta else None
        if group not in TARGET_SETS:
            continue
        h = out.setdefault(se.exercise.name, {"group": group, "times": 0, "week_sets": 0, "days": set()})
        day = when.date()
        h["days"].add(day)
        h["times"] = len(h["days"])
        h["last"], h["row"] = day, se
        if day >= monday:
            h["week_sets"] += sum(1 for s in se.sets if (s.set_type or "").upper() != "WARMUP" and (s.reps or 0) > 0)
    return out


def week_sets(hist: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    done: Dict[str, int] = defaultdict(int)
    for h in hist.values():
        done[h["group"]] += h["week_sets"]
    return {g: done[g] for g in TARGET_SETS}


def _blocked(db: Session) -> set:
    return AVOID | {k for keys in get_excludes(db).values() for k in keys}


def _candidates(db: Session, hist, group: str, today: date, taken: Iterable[str]) -> List[str]:
    """Exercises of a muscle to choose from, the one left longest first (so old ones come back)."""
    blocked = _blocked(db) | set(taken)
    keys = [k for k, h in hist.items() if h["group"] == group and h["times"] >= MIN_TIMES
            and k not in blocked and (today - h["last"]).days >= 2]
    return sorted(keys, key=lambda k: (hist[k]["last"], k))


def _ranked_groups(done: Dict[str, int]) -> List[str]:
    order = list(TARGET_SETS)
    return sorted(order, key=lambda g: (done[g] / TARGET_SETS[g], order.index(g)))


def refuerzo(db: Session, today: date, size: int = REFUERZO_SIZE) -> List[StrengthExercise]:
    """A short upper session: one exercise per muscle, the shortest muscles first, then a second round."""
    hist = history(db, today)
    groups = _ranked_groups(week_sets(hist))
    picked: List[str] = []
    for _ in range(2):
        for g in groups:
            if len(picked) >= size:
                break
            options = _candidates(db, hist, g, today, picked)
            if options:
                picked.append(options[0])
    return [hist[k]["row"] for k in picked]


def missed(db: Session, today: date, planned: List[str]) -> List[StrengthExercise]:
    """Arms/shoulders with nothing done since an upper day this week, and not in today's plan."""
    hist = history(db, today)
    done = week_sets(hist)
    if not (done["Chest"] or done["Back"]):
        return []
    covered = {hist[k]["group"] for k in planned if k in hist}
    room = min(MAX_MISSED, MAX_DAY - len(planned))
    picked: List[str] = []
    for g in ACCESSORY_GROUPS:
        if len(picked) >= room:
            break
        if not done[g] and g not in covered:
            options = _candidates(db, hist, g, today, planned + picked)
            if options:
                picked.append(options[0])
    return [hist[k]["row"] for k in picked]


def rotation(db: Session, today: date, planned: List[str]) -> Dict[str, StrengthExercise]:
    """
    {planned exercise: the one that replaces it this 4-week block}. One accessory at most. The choice
    depends only on the date and on what he has done, so it stays the same for the whole block.
    """
    hist = history(db, today)
    blocked = _blocked(db)
    block = today.toordinal() // ROTATE_DAYS
    for key in planned:
        h = hist.get(key)
        if not h or h["group"] not in ACCESSORY_GROUPS:
            continue
        options = sorted(k for k, o in hist.items() if o["group"] == h["group"] and o["times"] >= MIN_TIMES and k not in blocked)
        if len(options) < 2:
            continue
        chosen = options[block % len(options)]
        if chosen != key and chosen not in planned:
            return {key: hist[chosen]["row"]}
        return {}
    return {}
