"""
Gym Workouts -> Garmin Connect
==============================
Keeps the user's own Garmin strength workouts (the ones they built and train
with) in sync with the app's suggestions, and schedules the next one in the
Garmin calendar so it shows up on the watch.

* Only gym splits (chest, legs, back, glutes, shoulders). Running and therapy
  workouts are never touched.
* For each split, the most recently edited workout with that name is used
  ("Copia de ..." duplicates are ignored).
* The workout structure stays as built: order, warm-ups, ramp-up sets,
  supersets and rests. Only the working sets change: weight (always lb) and
  target reps; each exercise gets a short note with sets x reps, last time and
  the reason, since the number of sets is not changed.
* Every update is logged with a full backup of the workout as it was.
"""

import copy
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..analytics.plan import get_today_plan
from ..database.models import GarminWorkoutPush
from ..workouts.naming import DEFAULT_ROTATION, _norm, classify_split_from_name
from ..workouts.rules import resolve_exercise_info

logger = logging.getLogger("garmin_workout_push")

LB_PER_KG = 2.20462262
POUND_UNIT = {"unitId": 9, "unitKey": "pound", "factor": 453.59237}
NOTE_MAX_CHARS = 120


def local_today() -> date:
    """Today in the user's timezone (the server/cron runs in UTC)."""
    tz_name = os.getenv("APP_TZ", "America/Bogota")
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


# ---------------- Workout templates ----------------

def find_templates(workouts: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """split -> most recently edited Garmin strength workout for it."""
    out: Dict[str, Dict[str, Any]] = {}
    for w in workouts:
        if (w.get("sportType") or {}).get("sportTypeKey") != "strength_training":
            continue
        name = w.get("workoutName") or ""
        if _norm(name).startswith("copia"):
            continue
        split = classify_split_from_name(name)
        if split not in DEFAULT_ROTATION:
            continue
        stamp = w.get("updatedDate") or w.get("createdDate") or ""
        if split not in out or stamp > (out[split].get("updatedDate") or out[split].get("createdDate") or ""):
            out[split] = w
    return out


def _exec_steps(steps: List[Dict[str, Any]], parent: Optional[Dict[str, Any]] = None) -> Iterator[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    for s in steps:
        if s.get("type") == "RepeatGroupDTO":
            yield from _exec_steps(s.get("workoutSteps") or [], s)
        else:
            yield s, parent


def _all_steps(workout: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    out = []
    for seg in workout.get("workoutSegments") or []:
        out.extend(_exec_steps(seg.get("workoutSteps") or []))
    return out


def _weight_lb(step: Dict[str, Any]) -> Optional[float]:
    v = step.get("weightValue")
    if v is None:
        return None
    unit = (step.get("weightUnit") or {}).get("unitKey")
    return float(v) * LB_PER_KG if unit == "kilogram" else float(v)


def to_pounds(workout: Dict[str, Any]) -> int:
    """Converts every weight of the workout to lb (rounded to 0.5). Returns how many steps changed."""
    n = 0
    for step, _ in _all_steps(workout):
        unit = (step.get("weightUnit") or {}).get("unitKey")
        if unit == "pound" or not step.get("weightUnit"):
            continue
        w = _weight_lb(step)
        if w is not None:
            step["weightValue"] = round(w * 2) / 2
        step["weightUnit"] = dict(POUND_UNIT)
        n += 1
    return n


def _is_exercise(step: Dict[str, Any]) -> bool:
    kind = (step.get("stepType") or {}).get("stepTypeKey")
    return kind in ("interval", "warmup") and bool(step.get("category") or step.get("exerciseName"))


def _top_reps(reps: str) -> Optional[int]:
    nums = [int(n) for n in re.findall(r"\d+", reps or "")]
    return max(nums) if nums else None


def _note(ex: Dict[str, Any], workout_weight: float = 0.0) -> str:
    sug, last = ex["suggestion"], ex["last"]
    w = sug["suggested_weight"]
    if w <= 0 and workout_weight > 0:
        # History has no weight for it (not logged on the watch): keep the one in the workout.
        w = workout_weight
    target = f"{sug['suggested_sets']}x{sug['suggested_reps']} @ {w:g} lb" if w > 0 else f"{sug['suggested_sets']}x{sug['suggested_reps']} BW"
    last_reps = ",".join(str(r) for r in last["reps_at_top"]) or "-"
    last_str = f"{last['weight']:g}x{last_reps}" if last["weight"] > 0 else f"BW x{last_reps}"
    action = sug["action"]
    if action == "INCREASE_WEIGHT":
        tag = f"UP +{w - last['weight']:g} lb"
    elif action == "DELOAD":
        tag = f"DOWN {w - last['weight']:g} lb"
    elif action == "RETRY_WEIGHT":
        tag = "retry weight"
    elif action == "HOLD":
        tag = "hold"
    else:
        tag = "+1 rep"
    parts = [target, f"last {last_str}", tag]
    adj = sug.get("running_adjustment")
    if adj and adj["level"] != "fresh":
        parts.append("run: 2 RIR" if adj["level"] in ("fatigued", "heavy") else "run: 1-2 RIR")
    return " | ".join(parts)[:NOTE_MAX_CHARS]


def apply_plan(workout: Dict[str, Any], exercises: List[Dict[str, Any]], description: Optional[str] = None) -> Dict[str, Any]:
    """
    Writes the plan into the workout (in place): working-set weight + target reps
    + note. Returns a summary of what changed and what could not be matched.
    """
    name = workout.get("workoutName") or ""
    by_key = {e["exercise_key"]: e for e in exercises if e.get("exercise_key")}
    steps = [(s, p) for s, p in _all_steps(workout) if _is_exercise(s)]

    # Heaviest weight per raw exercise in this workout (same idea as the activity parser).
    raw_max: Dict[str, float] = {}
    for s, _ in steps:
        raw = (s.get("exerciseName") or s.get("category") or "").upper()
        raw_max[raw] = max(raw_max.get(raw, 0.0), _weight_lb(s) or 0.0)

    groups: Dict[str, List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]] = {}
    for s, p in steps:
        raw = (s.get("exerciseName") or s.get("category") or "").upper()
        key, _, _ = resolve_exercise_info(raw, s.get("category") or "", name, best_weight_lb=raw_max[raw])
        groups.setdefault(key, []).append((s, p))

    changes, unmatched = [], []
    for key, items in groups.items():
        ex = by_key.get(key)
        if not ex:
            unmatched.append(key)
            continue
        sug = ex["suggestion"]
        top = max((_weight_lb(s) or 0.0) for s, _ in items)
        # Working sets = interval steps at the heaviest weight; lighter ramp-ups and warm-ups stay as built.
        working = [
            (s, p) for s, p in items
            if (s.get("stepType") or {}).get("stepTypeKey") == "interval" and (_weight_lb(s) or 0.0) >= top - 0.5
        ]
        if not working:
            continue
        note = _note(ex, top)
        new_reps = _top_reps(sug["suggested_reps"])
        before = working[0][0]
        entry = {
            "exercise": ex["name"],
            "exercise_key": key,
            "action": sug["action"],
            "from_weight": round(_weight_lb(before) or 0.0, 1),
            "to_weight": sug["suggested_weight"] if sug["suggested_weight"] > 0 else round(top, 1),
            "from_reps": before.get("endConditionValue"),
            "to_reps": new_reps,
            "sets_in_workout": sum((p or {}).get("numberOfIterations") or 1 for s, p in working),
            "suggested_sets": sug["suggested_sets"],
            "note": note,
        }
        for s, _ in working:
            if sug["suggested_weight"] > 0:
                s["weightValue"] = float(sug["suggested_weight"])
                s["weightUnit"] = dict(POUND_UNIT)
            if new_reps and (s.get("endCondition") or {}).get("conditionTypeKey") == "reps":
                s["endConditionValue"] = float(new_reps)
            s["description"] = note
        changes.append(entry)

    if description is not None:
        workout["description"] = description[:500]
    matched = {c["exercise_key"] for c in changes}
    return {
        "changes": changes,
        "unmatched_in_workout": unmatched,
        "not_in_workout": [e["name"] for e in exercises if e.get("exercise_key") not in matched and not e.get("skipped_last_time")],
    }


# ---------------- Orchestration ----------------

def _scheduled_on(client, workout_id: int, day: date) -> Optional[int]:
    """Id of an existing calendar entry of this workout on that day, if any."""
    try:
        cal = client.get_scheduled_workouts(day.year, day.month) or {}
    except Exception as e:
        logger.warning(f"Could not read Garmin calendar: {e}")
        return None
    for item in cal.get("calendarItems") or []:
        if item.get("itemType") == "workout" and str(item.get("workoutId")) == str(workout_id) and item.get("date") == day.isoformat():
            return item.get("id")
    return None


def push_session(
    db: Session,
    client,
    target_date: date,
    split: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Updates the Garmin workout of the gym session planned for `target_date`
    and schedules it on that day. With split=None the week planner decides
    (nothing is sent on days without a planned gym session).
    """
    plan = get_today_plan(db, target_date)
    day = next((d for d in plan["week"] if d["date"] == target_date.isoformat()), None)
    if split is None:
        gym = (day or {}).get("gym")
        if not gym or gym["status"] != "suggested":
            return {"status": "SKIPPED", "date": target_date.isoformat(), "message": "No gym session planned for that day."}
        split = gym["split"]
    if split != plan["selected_split"]:
        plan = get_today_plan(db, target_date, split)
    session_plan = plan["plan"]
    if not session_plan or not session_plan["exercises"]:
        return {"status": "SKIPPED", "date": target_date.isoformat(), "split": split, "message": "No history for this split yet."}

    templates = find_templates(client.get_workouts(0, 100) or [])
    tpl = templates.get(split)
    if not tpl:
        return {"status": "FAILED", "date": target_date.isoformat(), "split": split, "message": f"No Garmin workout found for '{split}'."}

    workout_id = int(tpl["workoutId"])
    workout = client.get_workout_by_id(workout_id)
    backup = copy.deepcopy(workout)
    converted = to_pounds(workout)
    load = session_plan.get("load_context") or {}
    desc = f"Auto plan for {target_date.isoformat()}"
    if load.get("notes"):
        desc += f" - {load['label']}: {', '.join(load['notes'])}"
    summary = apply_plan(workout, session_plan["exercises"], desc)

    log = GarminWorkoutPush(
        target_date=target_date,
        split=split,
        garmin_workout_id=workout_id,
        workout_name=workout.get("workoutName"),
        changes_json=json.dumps(summary, ensure_ascii=False),
        backup_json=json.dumps(backup, ensure_ascii=False),
    )
    result = {
        "date": target_date.isoformat(),
        "split": split,
        "workout_id": workout_id,
        "workout_name": workout.get("workoutName"),
        "converted_to_lb": converted,
        "load_context": load,
        **summary,
    }

    if dry_run:
        log.status = "DRY_RUN"
        log.backup_json = None
        db.add(log)
        db.commit()
        return {"status": "DRY_RUN", **result}

    try:
        client.update_workout(workout_id, workout)

        # One auto-scheduled workout per day: drop the ones this app put there before for another workout.
        previous = (
            db.query(GarminWorkoutPush)
            .filter(GarminWorkoutPush.target_date == target_date, GarminWorkoutPush.status == "SUCCESS")
            .filter(GarminWorkoutPush.scheduled_workout_id.isnot(None))
            .all()
        )
        for p in previous:
            if p.garmin_workout_id != workout_id:
                try:
                    client.unschedule_workout(p.scheduled_workout_id)
                except Exception as e:
                    logger.warning(f"Could not unschedule {p.scheduled_workout_id}: {e}")
                p.scheduled_workout_id = None

        scheduled_id = _scheduled_on(client, workout_id, target_date)
        if scheduled_id is None:
            resp = client.schedule_workout(workout_id, target_date.isoformat()) or {}
            scheduled_id = resp.get("workoutScheduleId") or resp.get("id")
        log.scheduled_workout_id = scheduled_id
        log.status = "SUCCESS"
        log.message = f"Updated '{workout.get('workoutName')}' and scheduled it for {target_date.isoformat()}."
        result["scheduled_workout_id"] = scheduled_id
    except Exception as e:
        log.status = "FAILED"
        log.message = str(e)
        db.add(log)
        db.commit()
        logger.error(f"Garmin workout push failed: {e}", exc_info=True)
        return {"status": "FAILED", "message": str(e), **result}

    db.add(log)
    db.commit()
    return {"status": "SUCCESS", "message": log.message, "push_id": log.id, **result}


def restore_push(db: Session, client, push_id: int) -> Dict[str, Any]:
    """Puts a Garmin workout back exactly as it was before a given push."""
    log = db.get(GarminWorkoutPush, push_id)
    if not log or not log.backup_json:
        raise ValueError("Push not found or it has no backup.")
    client.update_workout(log.garmin_workout_id, json.loads(log.backup_json))
    return {"status": "RESTORED", "workout_id": log.garmin_workout_id, "workout_name": log.workout_name}


def push_to_dict(p: GarminWorkoutPush) -> Dict[str, Any]:
    return {
        "id": p.id,
        "created_at": p.created_at.isoformat() + "Z" if p.created_at else None,
        "date": p.target_date.isoformat(),
        "split": p.split,
        "workout_id": p.garmin_workout_id,
        "workout_name": p.workout_name,
        "status": p.status,
        "message": p.message,
        "scheduled": p.scheduled_workout_id is not None,
        "has_backup": bool(p.backup_json),
        "summary": json.loads(p.changes_json) if p.changes_json else None,
    }
