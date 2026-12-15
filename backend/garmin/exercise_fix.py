"""
Fix exercise names in the user's Garmin workouts
================================================
Several exercises were saved in Garmin workouts with the closest name the user
could find on the watch (e.g. "Step Climb", which Garmin files under core, for
a dumbbell box step-up). This swaps them for Garmin's exact exercise, so the
watch shows the right name/animation and future activities are logged right.

* Only strength workouts; every changed workout gets a full backup in
  garmin_workout_pushes (status RENAME) and can be restored with the existing
  /garmin/workouts/pushes/{id}/restore endpoint.
* Some swaps depend on the workout (the same stand-in was used for two
  different exercises): those only apply when the split matches.
* rules.CANONICAL maps both the old and the new names to the same internal
  exercise, so the app's history doesn't split.
"""

import copy
import json
import logging
from datetime import date
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.models import GarminWorkoutPush
from ..workouts.naming import _norm, classify_split_from_name

logger = logging.getLogger("garmin_exercise_fix")

# (old category or None for any, old exerciseName) -> (new category, new exerciseName, only in these splits or None)
FIXES: Dict[Tuple[Optional[str], str], Tuple[str, str, Optional[Tuple[str, ...]]]] = {
    ("SQUAT", "BARBELL_SIFF_SQUAT"): ("SQUAT", "BARBELL_BACK_SQUAT", None),
    (None, "GLUTE_BRIDGE"): ("HIP_RAISE", "BARBELL_HIP_THRUST_WITH_BENCH", None),
    ("SQUAT", "GOBLET_SQUAT"): ("LUNGE", "DUMBBELL_SIDE_LUNGE", None),
    ("SQUAT", "DUMBBELL_SPLIT_SQUAT"): ("LUNGE", "DUMBBELL_LUNGE", None),
    ("CRUNCH", "STEP_CLIMB"): ("SQUAT", "DUMBBELL_STEP_UP", None),
    ("CRUNCH", "WEIGHTED_STEP_CLIMB"): ("SQUAT", "DUMBBELL_STEP_UP", None),
    ("LATERAL_RAISE", "ALTERNATING_LATERAL_RAISE_WITH_STATIC_HOLD"): ("LATERAL_RAISE", "ONE_ARM_CABLE_LATERAL_RAISE", None),
    (None, "KNEE_TO_CHEST"): ("LEG_RAISE", "HANGING_KNEE_RAISE", None),
    ("CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE"): ("CALF_RAISE", "WEIGHTED_SEATED_CALF_RAISE", None),
    ("CALF_RAISE", "STANDING_CALF_RAISE"): ("CALF_RAISE", "WEIGHTED_SEATED_CALF_RAISE", None),
    ("WARM_UP", "ANKLE_DORSIFLEXION_WITH_BAND"): ("CALF_RAISE", "SEATED_DUMBBELL_TOE_RAISE", None),
    ("FLYE", "DUMBBELL_FLYE"): ("LATERAL_RAISE", "DUMBBELL_LATERAL_RAISE", None),
    ("ROW", "SEATED_CABLE_ROW"): ("ROW", "V_GRIP_CABLE_ROW", None),
    ("PULL_UP", "REVERSE_GRIP_PULLDOWN"): ("PULL_UP", "LAT_PULLDOWN", None),  # he does the normal grip
    ("SIT_UP", "SIT_UP"): ("CRUNCH", "WEIGHTED_CRUNCH", None),
    # same stand-in, two exercises: decided by the workout
    ("FLYE", "KNEELING_REAR_FLYE"): ("ROW", "FACE_PULL", ("shoulders",)),
    ("HIP_STABILITY", "WEIGHTED_STANDING_HIP_ABDUCTION"): ("HIP_STABILITY", "WEIGHTED_STANDING_ADDUCTION", ("legs",)),
}


def _steps(steps: List[Dict[str, Any]]) -> Iterator[Dict[str, Any]]:
    for s in steps or []:
        if s.get("workoutSteps"):  # repeat groups / supersets
            yield from _steps(s["workoutSteps"])
        else:
            yield s


def _all_exercise_steps(workout: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for seg in workout.get("workoutSegments") or []:
        for s in _steps(seg.get("workoutSteps") or []):
            if s.get("exerciseName") or s.get("category"):
                yield s


def fix_for(category: Optional[str], name: Optional[str], split: Optional[str]) -> Optional[Tuple[str, str]]:
    cat, ex = (category or "").upper(), (name or "").upper()
    rule = FIXES.get((cat, ex)) or FIXES.get((None, ex))
    if not rule:
        return None
    new_cat, new_ex, only = rule
    if only and split not in only:
        return None
    return new_cat, new_ex


def plan_workout(workout: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Changes that would be made to one workout (does not modify it)."""
    split = classify_split_from_name(workout.get("workoutName"))
    out, seen = [], set()
    for s in _all_exercise_steps(workout):
        fix = fix_for(s.get("category"), s.get("exerciseName"), split)
        if fix:
            key = (s.get("category"), s.get("exerciseName"))
            if key not in seen:
                seen.add(key)
                out.append({"from": f"{key[0]}/{key[1]}", "to": f"{fix[0]}/{fix[1]}"})
    return out


def apply_to_workout(workout: Dict[str, Any]) -> int:
    """Applies the fixes in place; returns the number of steps changed."""
    split = classify_split_from_name(workout.get("workoutName"))
    n = 0
    for s in _all_exercise_steps(workout):
        fix = fix_for(s.get("category"), s.get("exerciseName"), split)
        if fix:
            s["category"], s["exerciseName"] = fix
            n += 1
    return n


def fix_garmin_workouts(db: Session, client, apply: bool = False) -> Dict[str, Any]:
    """
    Looks at every strength workout in Garmin Connect and fixes the exercise names.
    With apply=False it only reports what would change.
    """
    from .workout_push import find_templates

    listed = [
        w for w in (client.get_workouts(0, 200) or [])
        if (w.get("sportType") or {}).get("sportTypeKey") == "strength_training"
    ]
    # The daily push uses the most recently edited workout of each split, so the
    # current templates are written LAST (and touched even without changes) to stay on top.
    template_ids = {int(t["workoutId"]) for t in find_templates(listed).values()}
    stamp = lambda w: w.get("updatedDate") or w.get("createdDate") or ""
    listed.sort(key=lambda w: (int(w["workoutId"]) in template_ids, stamp(w)))

    report = []
    for w in listed:
        workout_id = int(w["workoutId"])
        is_template = workout_id in template_ids
        full = client.get_workout_by_id(workout_id)
        changes = plan_workout(full)
        entry = {
            "workout_id": workout_id,
            "workout_name": full.get("workoutName"),
            "split": classify_split_from_name(full.get("workoutName")),
            "is_copy": _norm(full.get("workoutName")).startswith("copia"),
            "used_by_daily_push": is_template,
            "changes": changes,
            "exercises": sorted({f"{s.get('category')}/{s.get('exerciseName')}" for s in _all_exercise_steps(full)}),
        }
        if apply and changes:
            backup = copy.deepcopy(full)
            steps_changed = apply_to_workout(full)
            log = GarminWorkoutPush(
                target_date=date.today(),
                split=entry["split"] or "other",
                garmin_workout_id=workout_id,
                workout_name=full.get("workoutName"),
                changes_json=json.dumps({"exercise_renames": changes}, ensure_ascii=False),
                backup_json=json.dumps(backup, ensure_ascii=False),
            )
            try:
                client.update_workout(workout_id, full)
                log.status = "RENAME"
                log.message = f"Fixed {steps_changed} exercise steps in '{full.get('workoutName')}'."
                entry["status"] = "UPDATED"
            except Exception as e:
                log.status = "FAILED"
                log.message = str(e)[:500]
                entry["status"] = "FAILED"
                entry["error"] = str(e)[:300]
                logger.error(f"Could not update workout {workout_id}: {e}")
            db.add(log)
            db.commit()
            entry["backup_push_id"] = log.id
        elif apply and is_template and any(r["changes"] for r in report):
            try:
                client.update_workout(workout_id, full)  # unchanged, only keeps it the most recent
                entry["status"] = "TOUCHED"
            except Exception as e:
                entry["status"] = "TOUCH_FAILED"
                entry["error"] = str(e)[:300]
        report.append(entry)
    return {
        "applied": apply,
        "workouts": report,
        "workouts_to_change": sum(1 for r in report if r["changes"]),
    }
