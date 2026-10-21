"""
Next-Session Recommendations (double progression)
=================================================
Rule-based, transparent suggestions built only from the user's own history.
Warm-up sets are excluded (see workouts/sets.py).

Model: work inside a rep range at a fixed weight. When every working set at
the top weight reaches the top of the range, add weight and start again at the
bottom of the range. Otherwise keep the weight and add a rep.
"""

from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.models import Activity, Exercise, StrengthExercise, StrengthWorkout
from ..workouts.sets import set_signature

REP_RANGES: List[Tuple[int, int]] = [(4, 6), (6, 8), (8, 12), (12, 15), (15, 20)]


def _rep_range(reps_at_top: List[int]) -> Tuple[int, int]:
    if not reps_at_top:
        return (8, 12)
    m = median(reps_at_top)
    for lo, hi in REP_RANGES:
        if m <= hi:
            return (lo, hi)
    return REP_RANGES[-1]


def _increment(weight: float) -> float:
    return 5.0 if weight >= 40 else 2.5


def _fmt_w(w: float) -> str:
    return f"{w:g}"


def _session_summary(se: StrengthExercise, when) -> Dict[str, Any]:
    weights, reps = set_signature(se)
    top = max(weights) if weights else 0.0
    reps_at_top = [r for w, r in zip(weights, reps) if w == top]
    warmups = sum(1 for s in se.sets if (s.set_type or "").upper() == "WARMUP")
    return {
        "date": when.date().isoformat() if when else None,
        "weight": top,
        "reps_at_top": reps_at_top,
        "sets": [{"weight": w, "reps": r} for w, r in zip(weights, reps)],
        "working_sets": len(weights),
        "warmup_sets": warmups,
        "volume": round(sum(w * r for w, r in zip(weights, reps)), 1),
    }


def recent_sessions(db: Session, exercise_id: int, limit: int = 4, before=None) -> List[Tuple[StrengthExercise, Any]]:
    q = (
        db.query(StrengthExercise, Activity.start_time_local)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id == exercise_id)
    )
    if before is not None:
        q = q.filter(Activity.start_time_local < before)
    return q.order_by(Activity.start_time_local.desc()).limit(limit).all()


def build_suggestion(sessions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """sessions: newest first, output of _session_summary."""
    last = sessions[0]
    prev = sessions[1] if len(sessions) > 1 else None
    w = last["weight"]
    reps_top = last["reps_at_top"] or [0]
    n_sets = max(last["working_sets"], 1)
    lo, hi = _rep_range(reps_top + (prev["reps_at_top"] if prev and prev["weight"] == w else []))
    reasons: List[str] = []
    last_str = f"{_fmt_w(w)} lb × " + "-".join(str(r) for r in reps_top) if w > 0 else "bodyweight × " + "-".join(str(r) for r in reps_top)

    # Bodyweight / assisted: progress reps only
    if w <= 0:
        lo_t, hi_t = min(reps_top) + 1, max(reps_top) + 1
        return {
            "action": "ADD_REPS",
            "headline": "+1 rep per set",
            "suggested_weight": 0.0,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo_t}-{hi_t}" if lo_t != hi_t else f"{hi_t}",
            "reasons": [f"Last time: {last_str}.", "Bodyweight exercise: add one rep per set."],
            "confidence": 0.6 if prev else 0.5,
        }

    all_top = all(r >= hi for r in reps_top) and len(reps_top) >= min(n_sets, 2)
    if all_top:
        new_w = round(w + _increment(w), 1)
        reasons.append(f"Last time: {last_str} — every set reached {hi}+ reps.")
        reasons.append(f"Go up to {_fmt_w(new_w)} lb and aim for {lo}-{lo + 2} reps.")
        return {
            "action": "INCREASE_WEIGHT",
            "headline": f"⬆ {_fmt_w(new_w)} lb",
            "suggested_weight": new_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{lo + 2}",
            "reasons": reasons,
            "confidence": 0.9 if prev else 0.7,
        }

    if prev and w < prev["weight"]:
        reasons.append(f"Last time you dropped from {_fmt_w(prev['weight'])} to {_fmt_w(w)} lb ({last_str}).")
        target_w = prev["weight"]
        reasons.append(f"Try {_fmt_w(target_w)} lb again; if the first set falls below {lo} reps, stay at {_fmt_w(w)} lb.")
        return {
            "action": "RETRY_WEIGHT",
            "headline": f"↺ {_fmt_w(target_w)} lb",
            "suggested_weight": target_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{hi}",
            "reasons": reasons,
            "confidence": 0.7,
        }

    min_r, max_r = min(reps_top), max(reps_top)
    target_lo = min(min_r + 1, hi)
    target_hi = min(max_r + 1, hi)
    if prev and prev["weight"] == w and sum(reps_top) < sum(prev["reps_at_top"]):
        reasons.append(f"Last time: {last_str} (fewer reps than the session before).")
        reasons.append(f"Keep {_fmt_w(w)} lb and win back those reps before adding weight.")
        action, headline = "HOLD", f"= {_fmt_w(w)} lb"
    else:
        reasons.append(f"Last time: {last_str}.")
        reasons.append(f"Keep {_fmt_w(w)} lb and add a rep per set. When all sets hit {hi}, add weight.")
        action, headline = "ADD_REPS", f"= {_fmt_w(w)} lb, +1 rep"
    return {
        "action": action,
        "headline": headline,
        "suggested_weight": w,
        "suggested_sets": n_sets,
        "suggested_reps": f"{target_lo}-{target_hi}" if target_lo != target_hi else f"{target_hi}",
        "reasons": reasons,
        "confidence": 0.85 if prev else 0.6,
    }


def generate_exercise_recommendation(db: Session, exercise: Exercise, before=None) -> Optional[Dict[str, Any]]:
    rows = recent_sessions(db, exercise.id, limit=4, before=before)
    if not rows:
        return None
    sessions = [_session_summary(se, when) for se, when in rows]
    suggestion = build_suggestion(sessions)
    latest = sessions[0]
    muscle_group = exercise.metadata_info.muscle_group if exercise.metadata_info else "Other"
    return {
        "exercise_id": exercise.id,
        "exercise_name": exercise.display_name,
        "raw_name": exercise.name,
        "muscle_group": muscle_group,
        "latest_performance": {
            "date": latest["date"],
            "weight_lb": latest["weight"],
            "weight_kg": latest["weight"],
            "reps": max(latest["reps_at_top"]) if latest["reps_at_top"] else 0,
            "sets": latest["working_sets"],
            "volume_lb": latest["volume"],
            "volume_kg": latest["volume"],
            "set_list": latest["sets"],
        },
        "previous_performance": sessions[1] if len(sessions) > 1 else None,
        **suggestion,
    }


def get_all_recommendations(db: Session) -> List[Dict[str, Any]]:
    recommendations = []
    for ex in db.query(Exercise).all():
        rec = generate_exercise_recommendation(db, ex)
        if rec:
            recommendations.append(rec)
    recommendations.sort(key=lambda r: (r["confidence"], r["exercise_name"]), reverse=True)
    return recommendations
