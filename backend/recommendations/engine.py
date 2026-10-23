"""
Next-Session Recommendations (double progression)
=================================================
Rule-based, transparent suggestions built only from the user's own history.
Warm-up sets are excluded (see workouts/sets.py).

Model: work inside a rep range at a fixed weight. When every working set at
the top weight reaches the top of the range, add weight and start again at the
bottom of the range. Otherwise keep the weight and add a rep.

The last ~2 months of sessions are taken into account, not only the previous
one: a weight already handled in that window is retried sooner, and a weight
stuck for several sessions without rep gains triggers a small deload.
Weight steps per exercise come from workouts/increments.py.
"""

from datetime import datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.models import Activity, Exercise, StrengthExercise, StrengthWorkout
from ..workouts.increments import DEFAULT_INCREMENT_LB, weight_increment
from ..workouts.sets import set_signature

LOOKBACK_DAYS = 60
STALL_SESSIONS = 3

REP_RANGES: List[Tuple[int, int]] = [(4, 6), (6, 8), (8, 12), (12, 15), (15, 20)]


def _rep_range(reps_at_top: List[int]) -> Tuple[int, int]:
    if not reps_at_top:
        return (8, 12)
    m = median(reps_at_top)
    for lo, hi in REP_RANGES:
        if m <= hi:
            return (lo, hi)
    return REP_RANGES[-1]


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


def history_sessions(db: Session, exercise_id: int, before=None) -> List[Tuple[StrengthExercise, Any]]:
    """Sessions of the last LOOKBACK_DAYS before `before` (newest first); at least the last 4."""
    ref = before or datetime.now()
    rows = recent_sessions(db, exercise_id, limit=20, before=before)
    since = ref - timedelta(days=LOOKBACK_DAYS)
    window = [r for r in rows if r[1] is not None and r[1] >= since]
    return window if len(window) >= 4 else rows[:4]


def with_reps(sessions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drops sessions logged without reps (watch glitch): they say nothing about progress."""
    return [s for s in sessions if any(r > 0 for r in s["reps_at_top"])] or sessions


def _e1rm(weight: float, reps: int) -> float:
    return weight * (1 + reps / 30.0) if weight > 0 else 0.0


def _history(sessions: List[Dict[str, Any]], weight: float, lo: int) -> Dict[str, Any]:
    """Two-month context: best credible weight, sessions stuck at the current weight, strength trend."""
    best = None
    for s in sessions:
        if s["weight"] > 0 and max(s["reps_at_top"] or [0]) >= lo and (best is None or s["weight"] > best["weight"]):
            best = s
    streak = 0
    for s in sessions:
        if s["weight"] != weight:
            break
        streak += 1
    e1 = [max((_e1rm(s["weight"], r) for r in s["reps_at_top"]), default=0.0) for s in sessions]
    trend = round((e1[0] - e1[-1]) / e1[-1] * 100, 1) if len(e1) > 1 and e1[-1] > 0 else None
    return {
        "sessions": len(sessions),
        "since": sessions[-1]["date"],
        "best_weight": best["weight"] if best else None,
        "best_date": best["date"] if best else None,
        "sessions_at_current_weight": streak,
        "e1rm_change_pct": trend,
    }


def build_suggestion(sessions: List[Dict[str, Any]], increment: float = DEFAULT_INCREMENT_LB) -> Dict[str, Any]:
    """sessions: newest first (the last ~2 months), output of _session_summary."""
    result = _build_suggestion(with_reps(sessions), increment)
    result["increment"] = increment
    return result


def _build_suggestion(sessions: List[Dict[str, Any]], inc: float) -> Dict[str, Any]:
    last = sessions[0]
    prev = sessions[1] if len(sessions) > 1 else None
    w = last["weight"]
    reps_top = last["reps_at_top"] or [0]
    n_sets = max(last["working_sets"], 1)
    lo, hi = _rep_range(reps_top + (prev["reps_at_top"] if prev and prev["weight"] == w else []))
    hist = _history(sessions, w, lo)
    best_w = hist["best_weight"] or 0.0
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
            "history": hist,
        }

    all_top = all(r >= hi for r in reps_top) and len(reps_top) >= min(n_sets, 2)
    if all_top:
        new_w = round(w + inc, 1)
        reasons.append(f"Last time: {last_str} — every set reached {hi}+ reps.")
        reasons.append(f"Go up to {_fmt_w(new_w)} lb (+{_fmt_w(inc)}) and aim for {lo}-{lo + 2} reps.")
        if best_w >= new_w:
            reasons.append(f"You already handled {_fmt_w(best_w)} lb on {hist['best_date']}.")
        return {
            "action": "INCREASE_WEIGHT",
            "headline": f"⬆ {_fmt_w(new_w)} lb",
            "suggested_weight": new_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{lo + 2}",
            "reasons": reasons,
            "confidence": 0.9 if prev else 0.7,
            "history": hist,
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
            "history": hist,
        }

    # Below the best weight of the last 2 months and close to the top of the range: go back up.
    if best_w > w and len(reps_top) >= min(n_sets, 2) and all(r >= hi - 1 for r in reps_top):
        target_w = min(best_w, round(w + inc, 1))
        reasons.append(f"Last time: {last_str}, close to the top of the {lo}-{hi} range.")
        reasons.append(f"In the last 2 months you did {_fmt_w(best_w)} lb ({hist['best_date']}): go to {_fmt_w(target_w)} lb.")
        return {
            "action": "INCREASE_WEIGHT",
            "headline": f"⬆ {_fmt_w(target_w)} lb",
            "suggested_weight": target_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{lo + 2}",
            "reasons": reasons,
            "confidence": 0.75,
            "history": hist,
        }

    # Reps falling at the same weight for several sessions (and not about to reach the top of the
    # range): step back once and rebuild. Only when one step is a small drop (<= ~10%), so light
    # dumbbell/cable work is held instead of cut by 20-30%.
    streak = hist["sessions_at_current_weight"]
    near_top = sum(reps_top) / len(reps_top) >= hi - 1
    if streak >= STALL_SESSIONS and inc <= 0.1 * w and not near_top:
        first_at_w = sessions[streak - 1]
        if sum(reps_top) < sum(first_at_w["reps_at_top"]):
            new_w = round(w - inc, 1)
            reasons.append(f"{streak} sessions at {_fmt_w(w)} lb since {first_at_w['date']} without adding reps ({last_str}).")
            reasons.append(f"Drop to {_fmt_w(new_w)} lb, push every set to {hi} reps, then go back up.")
            return {
                "action": "DELOAD",
                "headline": f"⬇ {_fmt_w(new_w)} lb",
                "suggested_weight": new_w,
                "suggested_sets": n_sets,
                "suggested_reps": f"{hi - 1}-{hi}",
                "reasons": reasons,
                "confidence": 0.65,
                "history": hist,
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
        "history": hist,
    }


def generate_exercise_recommendation(db: Session, exercise: Exercise, before=None) -> Optional[Dict[str, Any]]:
    rows = history_sessions(db, exercise.id, before=before)
    if not rows:
        return None
    sessions = with_reps([_session_summary(se, when) for se, when in rows])
    suggestion = build_suggestion(sessions, weight_increment(exercise.name))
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
