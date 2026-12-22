"""
Activity Parser Service
=======================
Transforms raw Garmin Connect API payloads into normalized database entities.
Handles missing fields gracefully, converts units (grams -> kg, m/s -> min/km),
and groups strength sets cleanly into exercise sessions.
"""

import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from ..database.models import (
    Activity,
    ExerciseSet,
    RunningActivity,
    RunningSplit,
    StrengthExercise,
    StrengthWorkout,
)
from ..workouts.catalog import get_or_create_exercise
from ..workouts.naming import resolve_activity_naming
from ..workouts.sets import (
    WARMUP_TYPES,
    apply_auto_warmups,
    recompute_exercise_aggregates,
    recompute_workout_aggregates,
)

logger = logging.getLogger("activity_parser")


def parse_datetime(dt_str: Optional[str]) -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        # Standard formats from Garmin: 'YYYY-MM-DD HH:MM:SS' or ISO 8601
        if "T" in dt_str:
            clean = dt_str.replace("Z", "+00:00")
            return datetime.fromisoformat(clean)
        return datetime.strptime(dt_str[:19], "%Y-%m-%d %H:%M:%S")
    except Exception as e:
        logger.warning(f"Failed to parse datetime '{dt_str}': {e}")
        return None


def parse_activity_summary(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts normalized summary fields from raw Garmin activity item."""
    act_id = raw.get("activityId")
    if not act_id:
        raise ValueError("Missing activityId in raw activity")

    type_obj = raw.get("activityType", {})
    type_key = (type_obj.get("typeKey", "") if isinstance(type_obj, dict) else str(type_obj)).lower()

    if "running" in type_key:
        normalized_type = "RUNNING"
    elif "strength" in type_key:
        normalized_type = "STRENGTH_TRAINING"
    else:
        normalized_type = "OTHER"

    start_local = parse_datetime(raw.get("startTimeLocal"))
    if not start_local:
        start_local = parse_datetime(raw.get("startTimeGMT")) or datetime.utcnow()

    start_gmt = parse_datetime(raw.get("startTimeGMT"))

    duration = float(raw.get("duration") or raw.get("elapsedDuration") or 0.0)

    original_name = (raw.get("activityName") or "Garmin Activity").strip()
    display_name, split = resolve_activity_naming(original_name, normalized_type, type_key)

    return {
        "garmin_activity_id": int(act_id),
        "activity_name": display_name,
        "original_name": original_name,
        "workout_split": split,
        "activity_type": normalized_type,
        "raw_type_key": type_key,
        "start_time_local": start_local,
        "start_time_gmt": start_gmt,
        "duration_seconds": duration,
        "elapsed_duration_seconds": float(raw.get("elapsedDuration")) if raw.get("elapsedDuration") is not None else None,
        "moving_duration_seconds": float(raw.get("movingDuration")) if raw.get("movingDuration") is not None else None,
        "calories": int(raw.get("calories")) if raw.get("calories") is not None else None,
        "average_hr": int(round(raw.get("averageHR"))) if raw.get("averageHR") is not None else None,
        "max_hr": int(round(raw.get("maxHR"))) if raw.get("maxHR") is not None else None,
        **effort_metrics(raw),
    }


def effort_metrics(raw: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Garmin's Training Effect / training load from an activity summary (None when missing)."""
    def f(*keys):
        for k in keys:
            v = raw.get(k)
            if v is not None:
                try:
                    return round(float(v), 2)
                except (TypeError, ValueError):
                    return None
        return None

    extra = {k: raw[k] for k in EXTRA_METRIC_KEYS if raw.get(k) not in (None, "")}
    return {
        "aerobic_te": f("aerobicTrainingEffect"),
        "anaerobic_te": f("anaerobicTrainingEffect"),
        "training_load": f("activityTrainingLoad", "trainingLoad"),
        "metrics_json": json.dumps(extra) if extra else None,
    }


# Extra Garmin summary fields kept for the effort analysis (only the ones present are stored)
EXTRA_METRIC_KEYS = (
    "trainingEffectLabel",
    "hrTimeInZone_1", "hrTimeInZone_2", "hrTimeInZone_3", "hrTimeInZone_4", "hrTimeInZone_5",
    "vO2MaxValue", "avgPower", "normPower", "maxPower",
    "averageRunningCadenceInStepsPerMinute", "avgGroundContactTime", "avgVerticalOscillation",
    "differenceBodyBattery", "moderateIntensityMinutes", "vigorousIntensityMinutes",
    "directWorkoutFeel", "directWorkoutRpe", "minHR",
    "aerobicTrainingEffectMessage", "anaerobicTrainingEffectMessage",
)


def parse_running_activity(
    activity_db: Activity,
    raw_summary: Dict[str, Any],
    raw_splits: Optional[Dict[str, Any]] = None
) -> RunningActivity:
    """Parses running activity metrics and kilometre splits/laps."""
    dist_m = float(raw_summary.get("distance") or 0.0)
    avg_speed = float(raw_summary.get("averageSpeed") or 0.0)
    max_speed = float(raw_summary.get("maxSpeed")) if raw_summary.get("maxSpeed") is not None else None

    # Pace in seconds per km (1000m / (speed m/s))
    avg_pace_sec = (1000.0 / avg_speed) if avg_speed > 0.0 else 0.0

    running_act = RunningActivity(
        activity_id=activity_db.id,
        distance_meters=dist_m,
        average_speed_mps=avg_speed,
        max_speed_mps=max_speed,
        average_pace_sec_km=round(avg_pace_sec, 1),
        elevation_gain=float(raw_summary.get("elevationGain")) if raw_summary.get("elevationGain") is not None else None,
        elevation_loss=float(raw_summary.get("elevationLoss")) if raw_summary.get("elevationLoss") is not None else None,
        avg_cadence=float(raw_summary.get("avgCadence")) if raw_summary.get("avgCadence") is not None else None,
        avg_stride_length=float(raw_summary.get("avgStrideLength")) if raw_summary.get("avgStrideLength") is not None else None,
    )

    # Parse splits / laps
    if raw_splits:
        laps = raw_splits.get("lapDTOs") or raw_splits.get("splits") or []
        for idx, lap in enumerate(laps, start=1):
            lap_idx = int(lap.get("lapIndex") or idx)
            lap_dist = float(lap.get("distance") or 1000.0)
            lap_dur = float(lap.get("duration") or 0.0)
            lap_speed = float(lap.get("averageSpeed") or (lap_dist / lap_dur if lap_dur > 0 else 0.0))
            lap_pace = (1000.0 / lap_speed) if lap_speed > 0.0 else 0.0

            split = RunningSplit(
                lap_index=lap_idx,
                distance_meters=lap_dist,
                duration_seconds=lap_dur,
                pace_sec_km=round(lap_pace, 1),
                average_hr=int(round(lap.get("averageHR"))) if lap.get("averageHR") is not None else None,
                max_hr=int(round(lap.get("maxHR"))) if lap.get("maxHR") is not None else None,
                calories=int(lap.get("calories")) if lap.get("calories") is not None else None,
                elevation_gain=float(lap.get("elevationGain")) if lap.get("elevationGain") is not None else None,
                elevation_loss=float(lap.get("elevationLoss")) if lap.get("elevationLoss") is not None else None,
            )
            running_act.splits.append(split)

    return running_act


def grams_to_lbs(raw_grams: Optional[float]) -> float:
    """
    Converts Garmin raw grams to authentic gym plate weights in pounds (lbs).
    e.g. 59000g -> 130 lb, 11312g -> 25 lb, 26062g -> 57.5 lb, 45375g -> 100 lb.
    """
    if raw_grams is None or raw_grams <= 0.0:
        return 0.0
    val_lb = float(raw_grams) / 453.59237
    # Round to nearest integer if within 0.15 lb
    int_candidate = round(val_lb)
    if abs(val_lb - int_candidate) < 0.15:
        return float(int_candidate)
    # Round to nearest half-pound (e.g. 57.5, 12.5) if within 0.15 lb
    half_candidate = round(val_lb * 2.0) / 2.0
    if abs(val_lb - half_candidate) < 0.15:
        return float(half_candidate)
    return round(val_lb, 1)


def parse_strength_workout(
    db: Session,
    activity_db: Activity,
    raw_exercise_sets: Dict[str, Any]
) -> StrengthWorkout:
    """
    Parses strength training exerciseSets into exercises and individual sets.
    Converts weights to authentic gym pounds (lbs), merges supersets/biseries,
    and attaches rest times directly to active sets instead of polluting the table with REST rows.
    """
    from ..workouts.rules import resolve_exercise_info
    from ..workouts.units import pounds_not_grams, reps_per_leg, usual_weights

    sets_list = raw_exercise_sets.get("exerciseSets", [])

    workout = StrengthWorkout(
        activity_id=activity_db.id,
        total_volume_kg=0.0,
        total_sets_count=0,
        exercise_count=0,
        active_duration_seconds=0.0,
        rest_duration_seconds=0.0,
    )

    if not sets_list:
        return workout

    # Garmin sometimes sends the pound number x1000 instead of grams (see workouts/units.py)
    raw_best: Dict[str, float] = {}
    raw_all: List[float] = []
    for s_item in sets_list:
        w = float(s_item.get("weight") or 0.0)
        if (s_item.get("setType") or "").upper() == "REST" or w <= 0:
            continue
        raw_all.append(w)
        ex_list = s_item.get("exercises") or [{}]
        key = str((ex_list[0] or {}).get("name") or s_item.get("exerciseName") or "").strip().upper()
        if key:
            raw_best[key] = max(raw_best.get(key, 0.0), w)
    started = activity_db.start_time_local
    usual = usual_weights(db, list(raw_best), started) if raw_best and started else {}
    in_pounds = pounds_not_grams(raw_all, [(raw_best[k], v) for k, v in usual.items()], started.date() if started else None)

    def to_lb(raw: float) -> float:
        return round(raw / 1000.0, 1) if in_pounds else grams_to_lbs(raw)

    # First pass: compute maximum weight (in lbs) per raw exercise name in this workout
    max_weights_lb: Dict[str, float] = {}
    for s_item in sets_list:
        if (s_item.get("setType") or "").upper() == "REST":
            continue
        raw_w = s_item.get("weight")
        if raw_w is not None:
            w_lb = to_lb(float(raw_w))
            ex_list = s_item.get("exercises")
            r_name = ex_list[0].get("name") if ex_list and isinstance(ex_list, list) and isinstance(ex_list[0], dict) else s_item.get("exerciseName")
            if r_name:
                r_key = r_name.strip().upper()
                max_weights_lb[r_key] = max(max_weights_lb.get(r_key, 0.0), w_lb)

    exercise_map: Dict[int, StrengthExercise] = {}
    exercise_instances: List[StrengthExercise] = []
    last_active_set: Optional[ExerciseSet] = None

    total_active_sec = 0.0
    total_rest_sec = 0.0

    for s_item in sets_list:
        set_type = (s_item.get("setType") or "ACTIVE").upper()
        duration = float(s_item.get("duration") or 0.0)

        if set_type == "REST":
            total_rest_sec += duration
            # Associate rest duration with the active set that just completed
            if last_active_set is not None:
                last_active_set.rest_seconds = duration
            continue

        # ACTIVE set
        total_active_sec += duration

        # Extract raw exercise name & category
        ex_name = None
        ex_cat = None
        exercises_list = s_item.get("exercises")
        if exercises_list and isinstance(exercises_list, list) and len(exercises_list) > 0:
            first_ex = exercises_list[0]
            if isinstance(first_ex, dict):
                ex_name = first_ex.get("name")
                ex_cat = first_ex.get("category")

        if not ex_name:
            ex_name = s_item.get("exerciseName") or s_item.get("exerciseCategory") or "UNKNOWN_EXERCISE"
        if not ex_cat:
            ex_cat = s_item.get("exerciseCategory") or "OTHER"

        raw_key = ex_name.strip().upper()
        best_w_lb = max_weights_lb.get(raw_key, 0.0)

        # Weight conversion: Convert Garmin raw grams to authentic gym plate pounds (lbs)
        raw_weight = s_item.get("weight")
        weight_lb = to_lb(float(raw_weight)) if raw_weight is not None else 0.0

        # Reps: Garmin Connect uses 'repetitionCount' in real API (or fallback 'reps')
        reps = int(s_item.get("repetitionCount") or s_item.get("reps") or 0)

        # Filter out 1-second ghost sets (e.g. accidentally double-pressing lap at end of workout)
        if reps == 0 and weight_lb == 0.0 and duration < 3.0:
            continue

        # Apply exercise disambiguation & naming rules
        clean_key, display_name, muscle_group = resolve_exercise_info(
            raw_name=ex_name,
            raw_category=ex_cat,
            activity_name=activity_db.original_name or activity_db.activity_name,
            best_weight_lb=best_w_lb
        )
        reps = reps_per_leg(clean_key, reps)

        catalog_ex = get_or_create_exercise(
            db,
            raw_name=clean_key,
            raw_category=ex_cat,
            display_name=display_name,
            muscle_group=muscle_group
        )

        # Biserie / Superset grouping:
        # If this exercise already exists in this workout, reuse it and append the set!
        if catalog_ex.id in exercise_map:
            current_exercise_entity = exercise_map[catalog_ex.id]
        else:
            current_exercise_entity = StrengthExercise(
                exercise_id=catalog_ex.id,
                order_in_workout=len(exercise_instances) + 1,
                total_volume_kg=0.0,
                best_weight_kg=0.0,
                max_reps=0,
                total_active_sets=0,
            )
            exercise_map[catalog_ex.id] = current_exercise_entity
            exercise_instances.append(current_exercise_entity)

        # Set metrics in pounds (lb)
        set_volume_lb = weight_lb * reps
        current_exercise_entity.total_volume_kg += set_volume_lb
        if weight_lb > current_exercise_entity.best_weight_kg:
            current_exercise_entity.best_weight_kg = weight_lb
        if reps > current_exercise_entity.max_reps:
            current_exercise_entity.max_reps = reps
        current_exercise_entity.total_active_sets += 1

        garmin_warmup = set_type in WARMUP_TYPES
        ex_set = ExerciseSet(
            set_order=len(current_exercise_entity.sets) + 1,
            set_type="WARMUP" if garmin_warmup else "ACTIVE",
            set_type_source="GARMIN" if garmin_warmup else None,
            reps=reps,
            weight_kg=weight_lb,  # Values stored in lbs
            duration_seconds=duration,
            rest_seconds=None,
        )
        current_exercise_entity.sets.append(ex_set)
        last_active_set = ex_set

    # Warm-up detection: Garmin sends warm-ups as ACTIVE sets, so ramp-up sets
    # are flagged here and excluded from volume / best weight / reps.
    for ex_inst in exercise_instances:
        apply_auto_warmups(ex_inst)
        recompute_exercise_aggregates(ex_inst)

    workout.exercises = exercise_instances
    recompute_workout_aggregates(workout)
    workout.active_duration_seconds = total_active_sec
    workout.rest_duration_seconds = total_rest_sec

    return workout



def fill_effort_metrics(activity: Activity, raw: Dict[str, Any]) -> bool:
    """Backfills Training Effect / training load on an already stored activity. True if something changed."""
    changed = False
    for k, v in effort_metrics(raw).items():
        if v is not None and getattr(activity, k, None) is None:
            setattr(activity, k, v)
            changed = True
    return changed
