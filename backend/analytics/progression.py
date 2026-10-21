"""
Analytics and Progression Engine
================================
Implements:
1. get_last_valid_exercise_session: locates previous valid session skipping missed weeks.
2. analyze_progression: compares session metrics, 1RM estimations, and progression status.
3. get_exercise_history_by_week: weekly breakdown distinguishing NOT_TRAINED from NO_DATA.
"""

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database.models import Activity, Exercise, ExerciseSet, StrengthExercise, StrengthWorkout
from ..workouts.sets import working_sets


def calculate_1rm(weight_kg: float, reps: int) -> float:
    """Calculates estimated 1RM using the Epley formula: Weight * (1 + Reps / 30)."""
    if reps <= 0 or weight_kg <= 0:
        return round(weight_kg, 1)
    if reps == 1:
        return round(weight_kg, 1)
    # Epley formula
    return round(weight_kg * (1.0 + reps / 30.0), 1)


def get_last_valid_exercise_session(
    db: Session,
    exercise_id: int,
    before_datetime: datetime,
    exclude_exercise_instance_id: Optional[int] = None
) -> Optional[StrengthExercise]:
    """
    Finds the last valid session where this exercise was performed prior to before_datetime.
    DOES NOT assume the previous week had an entry.
    """
    query = (
        db.query(StrengthExercise)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id == exercise_id)
        .filter(Activity.start_time_local < before_datetime)
    )

    if exclude_exercise_instance_id:
        query = query.filter(StrengthExercise.id != exclude_exercise_instance_id)

    # Order descending by activity start date
    return query.order_by(Activity.start_time_local.desc()).first()


def analyze_progression(
    current: StrengthExercise,
    previous: Optional[StrengthExercise] = None,
    all_time_max_weight: Optional[float] = None
) -> Dict[str, Any]:
    """
    Analyzes progression between the current session and the last valid session.
    Calculates deltas for weight, repetitions, volume, estimated 1RM, and classifies
    the progress (Progression, Maintenance, Regression, or PR).
    """
    current_1rm = calculate_1rm(current.best_weight_kg, current.max_reps)

    if previous is None:
        return {
            "has_previous": False,
            "status": "FIRST_SESSION",
            "badge_text": "First session",
            "current": {
                "weight_kg": current.best_weight_kg,
                "max_reps": current.max_reps,
                "sets_count": current.total_active_sets,
                "volume_kg": current.total_volume_kg,
                "estimated_1rm": current_1rm,
            },
            "previous": None,
            "deltas": None,
            "is_pr": True if current.best_weight_kg > 0 else False,
        }

    prev_1rm = calculate_1rm(previous.best_weight_kg, previous.max_reps)

    weight_diff = round(current.best_weight_kg - previous.best_weight_kg, 2)
    reps_diff = current.max_reps - previous.max_reps
    vol_diff = round(current.total_volume_kg - previous.total_volume_kg, 1)
    orm_diff = round(current_1rm - prev_1rm, 1)

    is_pr = False
    if all_time_max_weight is not None:
        is_pr = current.best_weight_kg > all_time_max_weight
    else:
        is_pr = current.best_weight_kg > previous.best_weight_kg

    reps_note = f"{reps_diff:+d} reps" if reps_diff != 0 else "same reps"

    # Classification & human-friendly badge text
    if is_pr and weight_diff > 0:
        status = "NEW_PR"
        badge_text = f"🏆 New PR (+{weight_diff:g} lb, {reps_note})"
    elif weight_diff > 0:
        status = "PROGRESSION_WEIGHT"
        badge_text = f"📈 +{weight_diff:g} lb ({reps_note})"
    elif weight_diff == 0 and reps_diff > 0:
        status = "PROGRESSION_REPS"
        badge_text = f"📈 +{reps_diff} reps (same weight)"
    elif weight_diff == 0 and reps_diff == 0:
        if vol_diff > 0:
            status = "PROGRESSION_VOLUME"
            badge_text = f"📈 +{vol_diff:g} lb volume"
        elif vol_diff < 0:
            status = "DELOAD_VOLUME"
            badge_text = f"Same weight & reps ({vol_diff:g} lb volume)"
        else:
            status = "MAINTENANCE"
            badge_text = "Maintained (same weight & reps)"
    elif weight_diff < 0 or (weight_diff == 0 and reps_diff < 0):
        status = "REGRESSION"
        badge_text = f"📉 {weight_diff:+.1f} lb, {reps_diff:+d} reps"
    else:
        status = "MIXED"
        badge_text = f"{weight_diff:+.1f} lb, {reps_diff:+d} reps"

    return {
        "has_previous": True,
        "status": status,
        "badge_text": badge_text,
        "is_pr": is_pr,
        "current": {
            "weight_lb": current.best_weight_kg,
            "weight_kg": current.best_weight_kg,
            "max_reps": current.max_reps,
            "sets_count": current.total_active_sets,
            "volume_lb": current.total_volume_kg,
            "volume_kg": current.total_volume_kg,
            "estimated_1rm": current_1rm,
        },
        "previous": {
            "exercise_instance_id": previous.id,
            "workout_id": previous.workout_id,
            "weight_lb": previous.best_weight_kg,
            "weight_kg": previous.best_weight_kg,
            "max_reps": previous.max_reps,
            "sets_count": previous.total_active_sets,
            "volume_lb": previous.total_volume_kg,
            "volume_kg": previous.total_volume_kg,
            "estimated_1rm": prev_1rm,
        },
        "deltas": {
            "weight_diff_lb": weight_diff,
            "weight_diff_kg": weight_diff,
            "reps_diff": reps_diff,
            "volume_diff_lb": vol_diff,
            "volume_diff_kg": vol_diff,
            "estimated_1rm_diff": orm_diff,
        }
    }


def get_exercise_history_by_week(
    db: Session,
    exercise_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None
) -> List[Dict[str, Any]]:
    """
    Returns week-by-week history for the exercise from start_date to end_date.
    Differentiates between NOT_TRAINED and NO_DATA.
    Weeks are strictly Monday to Sunday.
    """
    if not end_date:
        end_date = date.today()

    # Find earliest activity date for this exercise if start_date not provided
    first_inst = (
        db.query(Activity.start_time_local)
        .join(StrengthWorkout, Activity.id == StrengthWorkout.activity_id)
        .join(StrengthExercise, StrengthWorkout.id == StrengthExercise.workout_id)
        .filter(StrengthExercise.exercise_id == exercise_id)
        .order_by(Activity.start_time_local.asc())
        .first()
    )

    if not start_date:
        if first_inst:
            start_date = first_inst[0].date()
        else:
            start_date = date(2026, 3, 23)

    # Adjust start_date to the Monday of that week
    start_monday = start_date - timedelta(days=start_date.weekday())
    end_sunday = end_date + timedelta(days=(6 - end_date.weekday()))

    # Fetch all instances of this exercise
    instances = (
        db.query(StrengthExercise, Activity.start_time_local)
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id == exercise_id)
        .order_by(Activity.start_time_local.asc())
        .all()
    )

    # Group instances by week Monday
    instances_by_week: Dict[date, List[StrengthExercise]] = {}
    best_session_dates: Dict[int, str] = {}
    for se, dt in instances:
        best_session_dates[se.id] = dt.date().isoformat()
        act_date = dt.date()
        week_mon = act_date - timedelta(days=act_date.weekday())
        if week_mon not in instances_by_week:
            instances_by_week[week_mon] = []
        instances_by_week[week_mon].append(se)

    result = []
    curr_mon = start_monday
    while curr_mon <= end_sunday:
        curr_sun = curr_mon + timedelta(days=6)
        week_label = f"{curr_mon.strftime('%d %b')} - {curr_sun.strftime('%d %b %Y')}"

        if curr_mon in instances_by_week:
            # Best session of the week = heaviest working weight, then most reps at it
            week_sessions = instances_by_week[curr_mon]
            best_session = max(week_sessions, key=lambda s: (s.best_weight_kg or 0.0, s.max_reps or 0))
            est_1rm = calculate_1rm(best_session.best_weight_kg, best_session.max_reps)

            ordered_sets = sorted(best_session.sets, key=lambda s: s.set_order or 0)
            active_sets = working_sets(ordered_sets) or ordered_sets  # warm-ups excluded
            warmup_count = len(ordered_sets) - len(active_sets)

            reps_list = [s.reps or 0 for s in active_sets]
            reps_breakdown = " - ".join(str(r) for r in reps_list) if reps_list else (str(best_session.max_reps) if best_session.max_reps else "—")

            weights_list = [round(s.weight_kg or 0.0, 1) for s in active_sets]
            working_weight = max(weights_list) if weights_list else best_session.best_weight_kg

            # Detect if weight dropped in later sets (fatigue / drop-set)
            weight_dropped = False
            weight_drop_note = None
            drop_indices = []
            if len(weights_list) > 1:
                drop_indices = [i for i in range(1, len(weights_list)) if weights_list[i] < max(weights_list[:i])]
                if drop_indices:
                    weight_dropped = True
                    first_idx = drop_indices[0]
                    weight_drop_note = f"Dropped to {weights_list[first_idx]:g} lb on set {first_idx + 1}"

            sets_detail = [
                {
                    "set_num": i + 1,
                    "reps": s.reps or 0,
                    "weight_lb": round(s.weight_kg, 1) if s.weight_kg is not None else round(working_weight, 1),
                    "is_drop": (i in drop_indices),
                }
                for i, s in enumerate(active_sets)
            ]

            result.append({
                "week_start": curr_mon.isoformat(),
                "week_end": curr_sun.isoformat(),
                "week_label": week_label,
                "session_date": best_session_dates.get(best_session.id),
                "status": "TRAINED",
                "weight_lb": working_weight,
                "weight_kg": working_weight,
                "best_weight_lb": best_session.best_weight_kg,
                "best_weight_kg": best_session.best_weight_kg,
                "reps_breakdown": reps_breakdown,
                "weight_dropped": weight_dropped,
                "weight_drop_note": weight_drop_note,
                "sets_detail": sets_detail,
                "warmup_sets": warmup_count,
                "reps": best_session.max_reps,
                "sets": best_session.total_active_sets,
                "volume_lb": best_session.total_volume_kg,
                "volume_kg": best_session.total_volume_kg,
                "estimated_1rm": est_1rm,
                "sessions_in_week": len(week_sessions),
            })
        else:
            result.append({
                "week_start": curr_mon.isoformat(),
                "week_end": curr_sun.isoformat(),
                "week_label": week_label,
                "session_date": None,
                "status": "NOT_TRAINED",
                "weight_lb": None,
                "weight_kg": None,
                "best_weight_lb": None,
                "best_weight_kg": None,
                "reps_breakdown": None,
                "weight_dropped": False,
                "weight_drop_note": None,
                "sets_detail": [],
                "warmup_sets": 0,
                "reps": None,
                "sets": None,
                "volume_lb": None,
                "volume_kg": None,
                "estimated_1rm": None,
                "sessions_in_week": 0,
            })

        curr_mon += timedelta(days=7)

    return result
