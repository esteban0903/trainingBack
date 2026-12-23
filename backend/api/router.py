"""
FastAPI REST API Endpoints
==========================
Clean, structured endpoints for Dashboard, Calendar, Running Details,
Strength Details (with automatic last_valid_session comparison),
Exercises, Custom Metadata, History, and Recommendations.
"""

import logging
import os
import urllib.parse
from datetime import date, datetime, timedelta
from datetime import date as _Date  # field names below shadow `date` inside Pydantic models
from functools import lru_cache
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from fastapi.responses import Response
from sqlalchemy.orm import Session, defer

from ..analytics.progression import (
    analyze_progression,
    get_exercise_history_by_week,
    get_last_valid_exercise_session,
)
from ..analytics.monthly_summary import get_monthly_calendar
from ..analytics.weekly_summary import get_weekly_calendar
from ..analytics.running_analytics import get_running_analytics
from ..analytics.manual import (
    CATEGORIES as MANUAL_CATEGORIES,
    has_photo_expr,
    manual_templates,
    optimize_photos,
    photo_ref_of,
    prune_photos,
    rename_template,
    set_template_pinned,
    store_photo,
    to_full_dict as manual_to_dict,
)
from ..analytics.plan import WEEKDAY_NAMES, get_auto, get_rotation, get_schedule, get_today_plan, set_auto, set_day_override, set_rotation, set_schedule
from ..analytics.run_plan import RUN_KINDS, planned_run_dict, planned_runs_payload, replace_planned_runs
from ..running.sessions import (
    delete_session,
    get_auto_send,
    preview as running_preview,
    remove_from_garmin,
    save_sessions,
    send_session,
    set_auto_send,
)
from ..database.memo import reads_once
from ..database.models import (
    ExerciseMedia,
    Activity,
    Exercise,
    ExerciseMetadata,
    ExerciseSet,
    GarminWorkoutPush,
    ManualSession,
    PlannedRun,
    RunningActivity,
    RunningSplit,
    StrengthExercise,
    StrengthWorkout,
    SyncLog,
)
from ..workouts import library
from ..workouts.catalog import get_or_create_exercise
from ..workouts.naming import GYM_SPLITS, split_meta
from ..workouts.rules import resolve_exercise_info
from ..workouts.sets import (
    is_warmup,
    recompute_exercise_aggregates,
    recompute_workout_aggregates,
)
from ..database.session import get_db
from ..media.service import (
    catalog_status,
    ensure_media,
    fill_missing_media,
    invalidate_versions,
    media_info,
    media_path,
    media_versions,
    refresh_catalog,
    search_candidates,
    set_media_choice,
)
from ..garmin.service import garmin_service
from ..auth import admin_token, is_owner, protection_enabled
from ..activities.parser import fill_effort_metrics
from ..garmin.exercise_fix import fix_garmin_workouts
from ..garmin.wellness import sync_wellness
from ..garmin.workout_push import local_today, push_session, push_to_dict, restore_push
from ..recommendations.engine import (
    generate_exercise_recommendation,
    get_all_recommendations,
)

PICTURES_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "pictures"))


def _clean_key(name: str) -> str:
    return name.lower().replace("-", " ").replace("_", " ").strip()


@lru_cache(maxsize=1)
def _picture_index() -> Dict[str, str]:
    """Scans the pictures folder once per process (it only changes on deploy)."""
    index: Dict[str, str] = {}
    if os.path.exists(PICTURES_DIR):
        for f in os.listdir(PICTURES_DIR):
            base, ext = os.path.splitext(f)
            if ext.lower() in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
                index[_clean_key(base)] = f"/pictures/{urllib.parse.quote(f)}"
    return index


def resolve_image(ex_name: str, current_img: Optional[str] = None) -> Optional[str]:
    """Returns the explicit image_url or automatically discovers matching image from pictures folder."""
    if current_img:
        return current_img
    return _picture_index().get(_clean_key(ex_name or ""))


def exercise_image(db: Session, ex: Exercise) -> Optional[str]:
    """
    Image priority: a custom URL set by the user > demo stored in our DB
    (ExerciseDB GIF / free-exercise-db photos) > the old static picture in /pictures.
    """
    meta = ex.metadata_info
    raw = meta.image_url if meta and meta.image_url else ex.image_url
    if raw and not raw.startswith("/pictures/"):
        return raw
    version = media_versions(db).get(ex.id)
    if version:
        return media_path(ex.id, version)
    return resolve_image(ex.display_name, raw)


def _check_cron_secret(authorization: Optional[str]) -> None:
    """If CRON_SECRET is configured (Vercel sends it as a Bearer token), require it (the owner key works too)."""
    secret = os.getenv("CRON_SECRET")
    owner = admin_token()
    if secret and authorization != f"Bearer {secret}" and not (owner and authorization == f"Bearer {owner}"):
        raise HTTPException(status_code=401, detail="Unauthorized")

router = APIRouter()
logger = logging.getLogger("api")


@router.get("/auth/check")
def auth_check(request: Request):
    """Is write protection on, and is this request the owner? (used by the frontend to show/hide edit buttons)"""
    return {"protected": protection_enabled(), "owner": (not protection_enabled()) or is_owner(request)}


# --- Pydantic Schemas ---
class SyncRequest(BaseModel):
    start_date: Optional[str] = None
    limit: Optional[int] = 100


class UpdateMetadataRequest(BaseModel):
    muscle_group: str
    image_url: Optional[str] = None
    notes: Optional[str] = None


class SetTypeRequest(BaseModel):
    is_warmup: bool


MAX_PHOTO_CHARS = 3_500_000  # ~2.6 MB image as base64 data URL


class ManualSessionPayload(BaseModel):
    session_date: date
    start_time: Optional[str] = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    category: str = "therapy"
    title: str = Field(..., min_length=1, max_length=150)
    description: Optional[str] = Field(None, max_length=5000)
    duration_minutes: Optional[int] = Field(None, ge=0, le=600)
    photo_data: Optional[str] = None
    remove_photo: bool = False
    # re-use the photo of an existing session without uploading it again
    copy_photo_from: Optional[int] = None


class PlannedRunItem(BaseModel):
    date: date
    kind: str = "easy"
    note: Optional[str] = Field(None, max_length=200)


class PlannedRunsPayload(BaseModel):
    start: date
    end: date
    runs: List[PlannedRunItem] = []


class RunTextRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)
    send: Optional[bool] = None  # None = follow the "auto send running" setting


class AppSettingsRequest(BaseModel):
    auto_send_running: bool


class WorkoutPushRequest(BaseModel):
    date: Optional[_Date] = None
    split: Optional[str] = None
    dry_run: bool = False
    overrides: Optional[Dict[str, Any]] = None  # edits made in the app: {remove, edit, add, warmups}
    preview: bool = False  # build the workout (warm-ups included) without writing anything


# --- Status and Sync Endpoints ---
@router.get("/status")
def get_system_status(db: Session = Depends(get_db)):
    return garmin_service.get_status(db)


@router.post("/sync")
def trigger_sync(payload: SyncRequest = SyncRequest(), db: Session = Depends(get_db)):
    try:
        res = garmin_service.sync_activities(
            db,
            start_date_str=payload.start_date,
            limit=payload.limit or 100
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    res["exercise_media"] = _fill_media_safely(db)
    res["wellness"] = _sync_wellness_safely(db)
    res["metrics_backfill"] = _backfill_once_safely(db)
    return res


def _sync_wellness_safely(db: Session) -> Dict[str, Any]:
    """Garmin Training Readiness / sleep / HRV of the last days (never breaks the sync)."""
    if garmin_service.mock_mode:
        return {"status": "SKIPPED"}
    try:
        stored = sync_wellness(db, garmin_service._get_client(), local_today(), days=2)
        return {"status": "OK", "days": list(stored)}
    except Exception as e:
        db.rollback()
        return {"status": "FAILED", "message": str(e)}


def _fill_media_safely(db: Session) -> Dict[str, Any]:
    """New exercises get their ExerciseDB GIF right after the sync (never breaks the sync)."""
    try:
        out = fill_missing_media(db, max_items=6, time_budget_s=8.0)
        invalidate_versions()
        return out
    except Exception as e:
        db.rollback()
        return {"status": "FAILED", "message": str(e)}


@router.get("/sync")
@router.get("/sync/cron")
def trigger_sync_get(
    start_date: Optional[str] = Query(None, description="ISO date YYYY-MM-DD"),
    limit: Optional[int] = Query(100, description="Max activities to fetch"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Cron-compatible GET endpoint for the daily synchronization (Vercel Cron, once a day in the morning:
    8:00 Mon-Fri, 9:00 Sat-Sun, Bogota time). It brings the new activities and last night's recovery data
    (sleep, HRV, Body Battery, Training Readiness), then TODAY's gym workout is recalculated with them and
    sent to Garmin (GARMIN_AUTO_PUSH=false disables it). Planned runs of the coming days are already stored."""
    _check_cron_secret(authorization)
    try:
        res = garmin_service.sync_activities(
            db,
            start_date_str=start_date,
            limit=limit or 100
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    res["exercise_media"] = _fill_media_safely(db)
    res["wellness"] = _sync_wellness_safely(db)
    res["metrics_backfill"] = _backfill_once_safely(db)
    if os.getenv("GARMIN_AUTO_PUSH", "true").lower() in ("true", "1", "yes") and not garmin_service.mock_mode:
        try:
            res["workout_push"] = push_session(db, garmin_service._get_client(), local_today())
        except Exception as e:
            res["workout_push"] = {"status": "FAILED", "message": str(e)}
    res["threshold"] = _sync_threshold_safely(db)
    res["run_auto"] = _auto_run_plan_safely(db)
    res["run_push"] = _push_today_run_safely(db)
    return res


def _sync_threshold_safely(db: Session) -> Dict[str, Any]:
    """The heart-rate zones of the runs come from the threshold the watch measures."""
    from ..running.targets import sync_threshold

    if garmin_service.mock_mode:
        return {"status": "SKIPPED"}
    try:
        return {"status": "OK", "threshold_hr": sync_threshold(db, garmin_service._get_client())}
    except Exception as e:
        db.rollback()
        return {"status": "FAILED", "message": str(e)}


def _auto_run_plan_safely(db: Session) -> Dict[str, Any]:
    """Morning sync: automatic distances are recalculated with the new runs and last night's recovery."""
    from ..running import auto_plan

    try:
        client = None if garmin_service.mock_mode else garmin_service._get_client()
        out = auto_plan.refresh(db, client, local_today())
        return out if out is not None else {"status": "SKIPPED"}
    except Exception as e:
        db.rollback()
        return {"status": "FAILED", "message": str(e)}


def _push_today_run_safely(db: Session) -> Dict[str, Any]:
    """Morning sync: today's pasted run goes to the watch again with targets from last night's recovery."""
    from ..running.targets import get_enabled

    if garmin_service.mock_mode or not get_enabled(db):
        return {"status": "SKIPPED"}
    from ..analytics.day_status import status_on

    if status_on(db, local_today()) == "sick":
        return {"status": "SKIPPED", "message": "Sick today"}
    row = db.query(PlannedRun).filter(PlannedRun.run_date == local_today()).first()
    if row is None or not row.workout_json:
        return {"status": "SKIPPED", "message": "No pasted run today"}
    try:
        sent = send_session(db, garmin_service._get_client(), local_today())
        return {"status": "OK" if not sent.send_error else "FAILED", "message": sent.send_error}
    except Exception as e:
        db.rollback()
        return {"status": "FAILED", "message": str(e)}


# --- Calendar Views (Week & Month) ---
@router.get("/calendar/week")
def get_week_view(
    target_date: Optional[str] = Query(None, alias="date", description="ISO date YYYY-MM-DD"),
    activity_type: Optional[str] = Query(None, description="Filter: all, running, gym"),
    db: Session = Depends(get_db)
):
    dt = None
    if target_date:
        try:
            dt = datetime.strptime(target_date[:10], "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    return get_weekly_calendar(db, dt, activity_type=activity_type)


@router.get("/calendar/month")
def get_month_view(
    target_date: Optional[str] = Query(None, alias="date", description="ISO date YYYY-MM-DD"),
    activity_type: Optional[str] = Query(None, description="Filter: all, running, gym"),
    db: Session = Depends(get_db)
):
    dt = None
    if target_date:
        try:
            dt = datetime.strptime(target_date[:10], "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    return get_monthly_calendar(db, dt, activity_type=activity_type)


# --- Activity Detail Endpoints ---
LEVEL_ADVICE = {
    "fresh": "Leg/glute day the day after: loads can progress as usual.",
    "caution": "Leg/glute day the day after: same plan, leave 1-2 reps in reserve.",
    "fatigued": "Leg/glute day the day after: no progression (same weight and reps).",
    "heavy": "Leg/glute day the day after: one step lighter.",
}


def run_effort_with_gym_impact(db: Session, act: Activity) -> Dict[str, Any]:
    """Effort of a run for this runner + what it means for a leg/glute day the next day."""
    from ..analytics.run_plan import get_runs, load_score
    from ..running.effort import analyze_activity

    res = analyze_activity(db, act)
    d = act.start_time_local.date()
    runs = get_runs(db, d - timedelta(days=1), d + timedelta(days=3), today=d + timedelta(days=1))
    impact = load_score(runs, d + timedelta(days=1), "legs")
    res["gym_impact"] = {"level": impact["level"], "label": impact["label"], "advice": LEVEL_ADVICE[impact["level"]], "notes": impact["notes"]}
    return res


@router.get("/activities/{activity_id}")
def get_activity_detail(activity_id: int, db: Session = Depends(get_db)):
    act = db.query(Activity).filter(Activity.id == activity_id).first()
    if not act:
        raise HTTPException(status_code=404, detail="Activity not found")

    meta = split_meta(act.workout_split)
    base_data = {
        "id": act.id,
        "garmin_activity_id": act.garmin_activity_id,
        "name": act.activity_name,
        "original_name": act.original_name,
        "split": act.workout_split,
        "split_emoji": meta["emoji"] if meta else None,
        "type": act.activity_type,
        "raw_type_key": act.raw_type_key,
        "start_time_local": act.start_time_local.isoformat(),
        "duration_seconds": act.duration_seconds,
        "duration_formatted": f"{int(act.duration_seconds // 60)} min {int(act.duration_seconds % 60)} s",
        "calories": act.calories,
        "average_hr": act.average_hr,
        "max_hr": act.max_hr,
    }

    # If Running Activity
    if act.activity_type == "RUNNING" and act.running:
        r = act.running
        splits_data = []
        for s in r.splits:
            splits_data.append({
                "lap_index": s.lap_index,
                "distance_m": round(s.distance_meters or 0.0),
                "distance_km": round(s.distance_meters / 1000.0, 2),
                "duration_seconds": s.duration_seconds,
                "duration_formatted": f"{int(s.duration_seconds // 60)}:{int(s.duration_seconds % 60):02d}",
                "pace_sec_km": s.pace_sec_km,
                "pace_formatted": f"{int(s.pace_sec_km // 60)}:{int(s.pace_sec_km % 60):02d} /km",
                "average_hr": s.average_hr,
                "max_hr": s.max_hr,
                "calories": s.calories,
                "elevation_gain": s.elevation_gain,
            })

        pace_sec = r.average_pace_sec_km
        base_data["running"] = {
            "distance_km": round(r.distance_meters / 1000.0, 2),
            "average_speed_mps": r.average_speed_mps,
            "average_pace": f"{int(pace_sec // 60)}:{int(pace_sec % 60):02d} /km" if pace_sec > 0 else "N/A",
            "elevation_gain": r.elevation_gain,
            "elevation_loss": r.elevation_loss,
            "avg_cadence": r.avg_cadence,
            "avg_stride_length": r.avg_stride_length,
            "splits": splits_data,
        }

    # If Strength Activity
    elif act.activity_type == "STRENGTH_TRAINING" and act.strength:
        s = act.strength
        exercises_data = []

        for se in sorted(s.exercises, key=lambda e: e.order_in_workout or 0):
            # Automatic comparison with last valid session!
            prev_session = get_last_valid_exercise_session(
                db=db,
                exercise_id=se.exercise_id,
                before_datetime=act.start_time_local,
                exclude_exercise_instance_id=se.id
            )
            progression = analyze_progression(current=se, previous=prev_session)

            sets_data = []
            for item in sorted(se.sets, key=lambda x: x.set_order or 0):
                rest_min = round(item.rest_seconds / 60.0, 1) if item.rest_seconds else None
                dur_min = round(item.duration_seconds / 60.0, 1) if item.duration_seconds else None
                sets_data.append({
                    "id": item.id,
                    "set_order": item.set_order,
                    "set_type": item.set_type,
                    "is_warmup": is_warmup(item),
                    "set_type_source": item.set_type_source,
                    "reps": item.reps,
                    "weight_lb": item.weight_kg,
                    "weight_kg": item.weight_kg,
                    "duration_seconds": item.duration_seconds,
                    "duration_minutes": dur_min,
                    "rest_seconds": item.rest_seconds,
                    "rest_minutes": rest_min,
                })

            muscle_grp = se.exercise.metadata_info.muscle_group if se.exercise.metadata_info else "Other"
            img_url = exercise_image(db, se.exercise)

            exercises_data.append({
                "exercise_instance_id": se.id,
                "exercise_id": se.exercise_id,
                "exercise_name": se.exercise.display_name,
                "muscle_group": muscle_grp,
                "image_url": img_url,
                "order": se.order_in_workout,
                "best_weight_lb": se.best_weight_kg,
                "best_weight_kg": se.best_weight_kg,
                "max_reps": se.max_reps,
                "total_active_sets": se.total_active_sets,
                "total_volume_lb": se.total_volume_kg,
                "total_volume_kg": se.total_volume_kg,
                "sets": sets_data,
                "progression": progression,
            })

        base_data["strength"] = {
            "total_volume_lb": s.total_volume_kg,
            "total_volume_kg": s.total_volume_kg,
            "total_sets": s.total_sets_count,
            "exercise_count": s.exercise_count,
            "active_duration_minutes": round((s.active_duration_seconds or 0) / 60.0, 1),
            "rest_duration_minutes": round((s.rest_duration_seconds or 0) / 60.0, 1),
            "exercises": exercises_data,
        }

    if act.activity_type == "RUNNING" and act.running:
        try:
            base_data["effort"] = run_effort_with_gym_impact(db, act)
        except Exception as e:  # the analysis must never break the activity page
            logger.warning(f"Effort analysis failed for activity {act.id}: {e}")
    return base_data


# --- Exercises and Metadata Endpoints ---
@router.get("/exercises")
def list_exercises(
    muscle_group: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(Exercise).join(ExerciseMetadata, Exercise.id == ExerciseMetadata.exercise_id, isouter=True)

    if muscle_group and muscle_group not in ("Todos", "All"):
        query = query.filter(ExerciseMetadata.muscle_group == muscle_group)

    # Exclude Unknown exercises and Standing Side Crunch as requested by user
    query = query.filter(
        ~Exercise.name.ilike("%unknown%"),
        ~Exercise.display_name.ilike("%unknown%"),
        ~Exercise.name.ilike("%standing_side_crunch%"),
        ~Exercise.display_name.ilike("%standing side crunch%")
    )

    if search:
        query = query.filter(Exercise.display_name.ilike(f"%{search}%"))

    exercises = query.order_by(Exercise.display_name.asc()).all()

    counts = dict(
        db.query(StrengthExercise.exercise_id, func.count(StrengthExercise.id))
        .group_by(StrengthExercise.exercise_id)
        .all()
    )

    result = []
    for ex in exercises:
        sessions_count = counts.get(ex.id, 0)
        if sessions_count == 0:
            continue

        meta = ex.metadata_info
        img_url = exercise_image(db, ex)

        result.append({
            "id": ex.id,
            "name": ex.name,
            "display_name": ex.display_name,
            "muscle_group": meta.muscle_group if meta else "Other",
            "image_url": img_url,
            "notes": meta.notes if meta else None,
            "sessions_count": sessions_count,
        })
    return result


@router.patch("/exercises/{exercise_id}/metadata")
def update_exercise_metadata(
    exercise_id: int,
    payload: UpdateMetadataRequest,
    db: Session = Depends(get_db)
):
    ex = db.query(Exercise).filter(Exercise.id == exercise_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Exercise not found")

    meta = db.query(ExerciseMetadata).filter(ExerciseMetadata.exercise_id == exercise_id).first()
    if not meta:
        meta = ExerciseMetadata(
            exercise_id=exercise_id,
            muscle_group=payload.muscle_group,
            image_url=payload.image_url,
            notes=payload.notes
        )
        db.add(meta)
    else:
        meta.muscle_group = payload.muscle_group
        if payload.image_url is not None:
            meta.image_url = payload.image_url
            ex.image_url = payload.image_url
        if payload.notes is not None:
            meta.notes = payload.notes

    db.commit()
    db.refresh(meta)

    return {
        "exercise_id": exercise_id,
        "muscle_group": meta.muscle_group,
        "image_url": meta.image_url,
        "notes": meta.notes,
        "status": "UPDATED",
    }


@router.get("/exercises/{exercise_id}/history")
def get_exercise_history(exercise_id: int, db: Session = Depends(get_db)):
    ex = db.query(Exercise).filter(Exercise.id == exercise_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Exercise not found")

    meta = ex.metadata_info
    img_url = exercise_image(db, ex)
    media_row = (
        db.query(ExerciseMedia)
        .options(defer(ExerciseMedia.data))
        .filter(ExerciseMedia.exercise_id == ex.id)
        .first()
    )
    history_weeks = get_exercise_history_by_week(db, exercise_id)
    rec = generate_exercise_recommendation(db, ex)

    # All-time PR metrics
    best_instance = (
        db.query(StrengthExercise)
        .filter(StrengthExercise.exercise_id == exercise_id)
        .order_by(StrengthExercise.best_weight_kg.desc())
        .first()
    )

    trained_weeks = sum(1 for w in history_weeks if w["status"] == "TRAINED")
    skipped_weeks = sum(1 for w in history_weeks if w["status"] == "NOT_TRAINED")

    return {
        "exercise_id": ex.id,
        "exercise_name": ex.display_name,
        "muscle_group": meta.muscle_group if meta else "Other",
        "image_url": img_url,
        "media": media_info(media_row),
        "notes": meta.notes if meta else None,
        "all_time_pr_weight_lb": best_instance.best_weight_kg if best_instance else 0.0,
        "all_time_pr_weight_kg": best_instance.best_weight_kg if best_instance else 0.0,
        "all_time_pr_reps": best_instance.max_reps if best_instance else 0,
        "total_weeks_analyzed": len(history_weeks),
        "trained_weeks_count": trained_weeks,
        "skipped_weeks_count": skipped_weeks,
        "weeks": history_weeks,
        "recommendation": rec,
    }


# --- Next Week Recommendations ---
@router.get("/recommendations/next-week")
def get_next_week_recommendations(db: Session = Depends(get_db)):
    return get_all_recommendations(db)


# --- Running Analytics & Coach Hub ---
@router.get("/running/analytics")
def get_running_analytics_endpoint(db: Session = Depends(get_db)):
    """Returns distance category brackets, PRs, workload progression, and full running history."""
    try:
        return get_running_analytics(db)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




# --- Warm-up toggle for a single set ---
@router.patch("/sets/{set_id}")
def update_set_type(set_id: int, payload: SetTypeRequest, db: Session = Depends(get_db)):
    """Mark/unmark a set as warm-up. Manual choices are never overwritten by auto-detection."""
    item = db.query(ExerciseSet).filter(ExerciseSet.id == set_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Set not found")
    item.set_type = "WARMUP" if payload.is_warmup else "ACTIVE"
    item.set_type_source = "USER"
    se = item.strength_exercise
    recompute_exercise_aggregates(se)
    recompute_workout_aggregates(se.workout)
    db.commit()
    return {
        "set_id": item.id,
        "is_warmup": payload.is_warmup,
        "exercise_instance_id": se.id,
        "best_weight_lb": se.best_weight_kg,
        "max_reps": se.max_reps,
        "total_active_sets": se.total_active_sets,
        "total_volume_lb": se.total_volume_kg,
    }


# --- Today's plan (which split to train + targets per exercise) ---
@router.get("/plan/today")
def get_plan_today(
    target_date: Optional[str] = Query(None, alias="date", description="User's local date YYYY-MM-DD"),
    split: Optional[str] = Query(None, description="chest, legs, back, glutes, shoulders"),
    db: Session = Depends(get_db),
):
    dt = None
    if target_date:
        try:
            dt = datetime.strptime(target_date[:10], "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    return get_today_plan(db, dt, split)


# --- Planned running days (used to adjust gym loads and spread the week) ---
@router.get("/running/recent-effort")
def recent_run_effort(limit: int = 6, db: Session = Depends(get_db)):
    """Last runs, each judged against the runner's own history; the latest one also says what it means for the gym."""
    return _recent_effort(db, max(1, min(limit, 20)))


@reads_once
def _recent_effort(db: Session, limit: int) -> Dict[str, Any]:
    from ..running.effort import analyze_many

    acts = (
        db.query(Activity)
        .filter(Activity.activity_type == "RUNNING")
        .order_by(Activity.start_time_local.desc())
        .limit(limit)
        .all()
    )
    if not acts:
        return {"runs": [], "latest_gym_impact": None}
    analyses = analyze_many(db, acts)
    runs = []
    for a in acts:
        res = analyses[a.id]
        runs.append({
            "activity_id": a.id,
            "name": a.activity_name,
            "date": res["date"],
            "distance_km": round(a.running.distance_meters / 1000, 2) if a.running and a.running.distance_meters else None,
            "type": res["type"],
            "type_label": res["type_label"],
            "effort": res["effort"],
            "effort_label": res["effort_label"],
            "verdict": res["verdict"],
            "reasons": res["reasons"],
            "performance": res.get("performance"),
        })
    latest = None
    try:
        latest = run_effort_with_gym_impact(db, acts[0])["gym_impact"]
    except Exception as e:  # never break the page for this
        logger.warning(f"gym impact failed: {e}")
    return {"runs": runs, "latest_gym_impact": latest}


@router.get("/running/kinds")
def list_run_kinds():
    return [{"key": k, **v} for k, v in RUN_KINDS.items()]


@router.get("/running/planned")
def get_planned_runs(
    start: str = Query(..., description="YYYY-MM-DD"),
    end: str = Query(..., description="YYYY-MM-DD"),
    db: Session = Depends(get_db),
):
    try:
        s, e = (datetime.strptime(x[:10], "%Y-%m-%d").date() for x in (start, end))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    return planned_runs_payload(db, s, e)


@router.put("/running/planned")
def set_planned_runs(payload: PlannedRunsPayload, db: Session = Depends(get_db)):
    """Replaces the planned runs of [start, end] (a week or a month) with `runs`."""
    if payload.end < payload.start or (payload.end - payload.start).days > 62:
        raise HTTPException(status_code=400, detail="Range must be at most ~2 months")
    for r in payload.runs:
        if r.kind not in RUN_KINDS:
            raise HTTPException(status_code=400, detail=f"kind must be one of {list(RUN_KINDS)}")
    # days cleared in the planner that had a session on the watch: take it off Garmin too
    kept = {r.date for r in payload.runs}
    on_watch = [
        (p.run_date, p.garmin_workout_id, p.garmin_schedule_id)
        for p in db.query(PlannedRun).filter(PlannedRun.run_date >= payload.start, PlannedRun.run_date <= payload.end)
        if p.garmin_workout_id and p.run_date not in kept
    ]
    replace_planned_runs(db, payload.start, payload.end, [r.model_dump() for r in payload.runs])
    db.commit()
    if on_watch and not garmin_service.mock_mode:
        client = garmin_service._get_client()
        for d, wid, sid in on_watch:
            try:
                remove_from_garmin(client, wid, sid)
            except Exception as e:
                logger.warning(f"Could not remove the Garmin workout of {d}: {e}")
    return planned_runs_payload(db, payload.start, payload.end)


# --- Pasted running sessions -> run plan + Garmin ---
@router.post("/running/sessions/preview")
def preview_running_sessions(payload: RunTextRequest):
    """Parses the pasted week (nothing is saved)."""
    return running_preview(payload.text, local_today())


@router.post("/running/sessions")
def save_running_sessions(payload: RunTextRequest, db: Session = Depends(get_db)):
    """Saves the pasted sessions in the run plan and (optionally) sends them to the watch."""
    try:
        rows = save_sessions(db, payload.text, local_today())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    send = payload.send if payload.send is not None else get_auto_send(db)
    if send and not garmin_service.mock_mode:
        client = garmin_service._get_client()
        rows = [send_session(db, client, r.run_date) for r in rows]
    return {"sent": bool(send and not garmin_service.mock_mode), "sessions": [planned_run_dict(r) for r in rows]}


@router.post("/running/sessions/{run_date}/send")
def send_running_session(run_date: date, db: Session = Depends(get_db)):
    """Creates/updates the Garmin workout of that day's pasted session and schedules it."""
    if garmin_service.mock_mode:
        raise HTTPException(status_code=400, detail="Not available in mock mode")
    try:
        row = send_session(db, garmin_service._get_client(), run_date)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return planned_run_dict(row)


class RunEditRequest(BaseModel):
    text: str = Field(..., min_length=3, max_length=4000)
    send: Optional[bool] = None


class RunMoveRequest(BaseModel):
    to: _Date


@router.get("/running/sessions/{run_date}/text")
def running_session_text(run_date: date, db: Session = Depends(get_db)):
    """The saved session as editable text (same format as when pasting)."""
    from ..running.sessions import session_edit_text

    try:
        return {"text": session_edit_text(db, run_date)}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/running/sessions/{run_date}")
def edit_running_session(run_date: date, payload: RunEditRequest, db: Session = Depends(get_db)):
    """Edits a saved session (steps, distance, title or date); re-sends it if it was on the watch."""
    from ..running.sessions import update_session

    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        row = update_session(db, client, run_date, payload.text, local_today(), payload.send)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return planned_run_dict(row)


@router.post("/running/sessions/{run_date}/move")
def move_running_session(run_date: date, payload: RunMoveRequest, db: Session = Depends(get_db)):
    """Moves the run to another day (also on the watch calendar)."""
    from ..running.sessions import move_session

    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        row = move_session(db, client, run_date, payload.to, local_today())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return planned_run_dict(row)


@router.delete("/running/sessions/{run_date}")
def delete_running_session(run_date: date, db: Session = Depends(get_db)):
    """Deletes that day's run from the plan, the Garmin calendar and the watch."""
    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        found = delete_session(db, client, run_date)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not remove it from Garmin: {e}")
    if not found:
        raise HTTPException(status_code=404, detail="No run planned that day")
    return {"deleted": run_date.isoformat()}


class RunAutoRequest(BaseModel):
    enabled: bool


@router.get("/running/auto")
def running_auto_plan(db: Session = Depends(get_db)):
    """Automatic distances: on/off and the plan the next 7 days would get (nothing is saved here)."""
    from ..running import auto_plan

    return {"enabled": auto_plan.get_enabled(db), "plan": auto_plan.build_plan(db, local_today())}


@router.put("/running/auto")
def set_running_auto_plan(payload: RunAutoRequest, db: Session = Depends(get_db)):
    """On: builds and saves the sessions (pasted ones in those days are kept to restore). Off: restores them."""
    from ..running import auto_plan

    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        return auto_plan.set_enabled(db, client, local_today(), payload.enabled)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/running/auto/apply")
def apply_running_auto_plan(db: Session = Depends(get_db)):
    """Recalculates now with the latest runs and recovery data and saves the sessions."""
    from ..running import auto_plan

    if not auto_plan.get_enabled(db):
        raise HTTPException(status_code=400, detail="Automatic distances are off")
    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        plan = auto_plan.build_plan(db, local_today())
        return {"plan": plan, **auto_plan.apply_plan(db, client, local_today(), plan)}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=502, detail=str(e))


class RoutineExcludesRequest(BaseModel):
    exercises: List[str] = []


@router.get("/routine/excludes")
def get_routine_excludes(db: Session = Depends(get_db)):
    """Exercises dropped for good from each gym day: {split: [exercise_key]}."""
    from ..workouts.routine_rules import get_excludes

    return get_excludes(db)


@router.put("/routine/excludes/{split}")
def set_routine_excludes(split: str, payload: RoutineExcludesRequest, db: Session = Depends(get_db)):
    """Sets which exercises never go on that gym day (empty list = none). Plan and Garmin pushes follow it."""
    from ..workouts.naming import SPLIT_BY_KEY
    from ..workouts.routine_rules import set_excludes

    if split not in SPLIT_BY_KEY:
        raise HTTPException(status_code=400, detail=f"Unknown split '{split}'")
    return set_excludes(db, split, payload.exercises)


@router.get("/settings/app")
def get_app_settings(db: Session = Depends(get_db)):
    return {"auto_send_running": get_auto_send(db)}


@router.put("/settings/app")
def update_app_settings(payload: AppSettingsRequest, db: Session = Depends(get_db)):
    set_auto_send(db, payload.auto_send_running)
    return {"auto_send_running": get_auto_send(db)}


# --- Gym workouts -> Garmin Connect ---
@router.post("/garmin/workouts/push")
def push_workout_to_garmin(payload: WorkoutPushRequest = WorkoutPushRequest(), db: Session = Depends(get_db)):
    """Updates the Garmin workout for a day's gym session and schedules it (default: tomorrow, planner's split)."""
    if garmin_service.mock_mode:
        raise HTTPException(status_code=400, detail="Not available in mock mode")
    target = payload.date or (local_today() + timedelta(days=1))
    try:
        return push_session(db, garmin_service._get_client(), target, payload.split, payload.dry_run or payload.preview,
                            payload.overrides, record=not payload.preview)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


LIBRARY_TO_APP_GROUP = {"Glutes": "Legs", "Cardio": "Other", "Full body": "Other"}


# --- Garmin exercise library (search in ES/EN, filter by muscle group, demo loaded on add) ---
class LibraryAddPayload(BaseModel):
    category: str
    exercise: str


@router.get("/exercise-library/search")
def library_search(
    q: str = Query("", max_length=80),
    group: Optional[str] = Query(None, max_length=20),
    limit: int = Query(60, ge=1, le=200),
    db: Session = Depends(get_db),
):
    return {"groups": library.GROUPS, "results": library.search(db, q, group, limit), "status": library.match_status(db)}


@router.get("/exercise-library/status")
def library_status(db: Session = Depends(get_db)):
    return library.match_status(db)


@router.post("/exercise-library/match")
def library_match(budget: float = Query(8.0, ge=1, le=20), reset: bool = False, db: Session = Depends(get_db)):
    """Precomputes the Garmin exercise -> demo matches (resumable: call again until remaining is 0)."""
    return library.compute_matches(db, budget_s=budget, reset=reset)


@router.post("/exercise-library/media")
def library_media(payload: LibraryAddPayload, db: Session = Depends(get_db)):
    """The exercise was added to a routine: now (and only now) create it and load its demo."""
    entry = library.by_key().get(library.key_of(payload.category, payload.exercise))
    if entry is None:
        raise HTTPException(status_code=404, detail="Unknown Garmin exercise")
    key, display, group = resolve_exercise_info(payload.exercise, payload.category)
    ex = get_or_create_exercise(db, key, payload.category, entry["name"], LIBRARY_TO_APP_GROUP.get(entry["group"], entry["group"]))
    stored = library.stored_match(db, entry["key"])
    row = None
    if stored is not None:
        try:
            from ..media.service import _catalog_entry, _get_row, _store
            cat = _catalog_entry(db, stored.source, stored.external_id)
            row = _get_row(db, ex)
            if cat is not None and cat.media_url and not (row.status == "OK" or row.locked):
                _store(row, cat, stored.score)
                db.commit()
        except Exception:
            db.rollback()
            row = None
    if row is None or row.status != "OK":
        row = ensure_media(db, ex)
    invalidate_versions()
    return {"exercise_id": ex.id, "name": ex.display_name, "image_url": exercise_image(db, ex), "media": media_info(row)}


@router.get("/garmin/workouts/pushes")
def list_workout_pushes(limit: int = Query(10, ge=1, le=50), db: Session = Depends(get_db)):
    rows = (
        db.query(GarminWorkoutPush)
        .filter(GarminWorkoutPush.status != "DRY_RUN")
        .order_by(GarminWorkoutPush.id.desc())
        .limit(limit)
        .all()
    )
    return [push_to_dict(p) for p in rows]


@router.post("/garmin/workouts/pushes/{push_id}/restore")
def restore_workout_push(push_id: int, db: Session = Depends(get_db)):
    """Puts the Garmin workout back exactly as it was before that push."""
    try:
        return restore_push(db, garmin_service._get_client(), push_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/garmin/workouts/exercise-fixes")
def preview_garmin_exercise_fixes(db: Session = Depends(get_db)):
    """Which exercise names in the Garmin workouts would be swapped for Garmin's exact exercise (no changes)."""
    if garmin_service.mock_mode:
        raise HTTPException(status_code=400, detail="Not available in mock mode")
    try:
        return fix_garmin_workouts(db, garmin_service._get_client(), apply=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/garmin/workouts/exercise-fixes")
def apply_garmin_exercise_fixes(db: Session = Depends(get_db)):
    """Swaps the stand-in exercise names in the Garmin workouts (each workout is backed up and restorable)."""
    if garmin_service.mock_mode:
        raise HTTPException(status_code=400, detail="Not available in mock mode")
    try:
        return fix_garmin_workouts(db, garmin_service._get_client(), apply=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Manual sessions (therapy / strengthening / mobility) ---
def _validate_manual(payload: ManualSessionPayload) -> None:
    if payload.category not in MANUAL_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"category must be one of {list(MANUAL_CATEGORIES)}")
    if payload.photo_data:
        if not payload.photo_data.startswith("data:image/"):
            raise HTTPException(status_code=400, detail="photo_data must be an image data URL")
        if len(payload.photo_data) > MAX_PHOTO_CHARS:
            raise HTTPException(status_code=413, detail="Photo too large (max ~2.5 MB)")


@router.get("/manual-sessions/categories")
def list_manual_categories():
    return [{"key": k, **v} for k, v in MANUAL_CATEGORIES.items()]


@router.get("/manual-sessions")
def list_manual_sessions(
    start: Optional[str] = Query(None, description="YYYY-MM-DD"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD"),
    db: Session = Depends(get_db),
):
    q = db.query(ManualSession)
    try:
        if start:
            q = q.filter(ManualSession.session_date >= datetime.strptime(start[:10], "%Y-%m-%d").date())
        if end:
            q = q.filter(ManualSession.session_date <= datetime.strptime(end[:10], "%Y-%m-%d").date())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    items = (
        q.add_columns(has_photo_expr().label("has_photo"))
        .options(defer(ManualSession.photo_data))
        .order_by(ManualSession.session_date.desc())
        .all()
    )
    out = []
    for m, has_photo in items:
        d = manual_to_dict(m, include_photo=False)
        d.pop("photo_data", None)
        d["has_photo"] = bool(has_photo)
        out.append(d)
    return out


@router.get("/manual-sessions/templates")
def list_manual_templates(db: Session = Depends(get_db)):
    """Distinct sessions already logged (same category + title) so they can be re-used in one tap."""
    return manual_templates(db)


@router.get("/manual-sessions/{session_id}")
def get_manual_session(session_id: int, db: Session = Depends(get_db)):
    m = db.query(ManualSession).filter(ManualSession.id == session_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Session not found")
    return manual_to_dict(m)


@router.post("/manual-sessions", status_code=201)
def create_manual_session(payload: ManualSessionPayload, db: Session = Depends(get_db)):
    _validate_manual(payload)
    m = ManualSession(
        session_date=payload.session_date,
        start_time=payload.start_time,
        category=payload.category,
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        duration_minutes=payload.duration_minutes,
        photo_id=store_photo(db, payload.photo_data) if payload.photo_data else photo_ref_of(db, payload.copy_photo_from),
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return manual_to_dict(m)


@router.put("/manual-sessions/{session_id}")
def update_manual_session(session_id: int, payload: ManualSessionPayload, db: Session = Depends(get_db)):
    _validate_manual(payload)
    m = db.query(ManualSession).filter(ManualSession.id == session_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Session not found")
    m.session_date = payload.session_date
    m.start_time = payload.start_time
    m.category = payload.category
    m.title = payload.title.strip()
    m.description = (payload.description or "").strip() or None
    m.duration_minutes = payload.duration_minutes
    if payload.remove_photo:
        m.photo_data = None
        m.photo_id = None
    elif payload.photo_data:
        m.photo_id = store_photo(db, payload.photo_data)
        m.photo_data = None
    elif payload.copy_photo_from:
        m.photo_id = photo_ref_of(db, payload.copy_photo_from) or m.photo_id
        if m.photo_id:
            m.photo_data = None
    db.flush()
    prune_photos(db)
    db.commit()
    db.refresh(m)
    return manual_to_dict(m)


@router.delete("/manual-sessions/{session_id}")
def delete_manual_session(session_id: int, db: Session = Depends(get_db)):
    m = db.query(ManualSession).filter(ManualSession.id == session_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Session not found")
    db.delete(m)
    db.flush()
    prune_photos(db)
    db.commit()
    return {"status": "DELETED", "id": session_id}


class TemplateRef(BaseModel):
    category: str
    title: str


class TemplateRename(TemplateRef):
    new_title: str = Field(..., min_length=1, max_length=150)


class TemplatePin(TemplateRef):
    pinned: bool = True


@router.put("/manual-sessions/templates/rename")
def rename_manual_template(payload: TemplateRename, db: Session = Depends(get_db)):
    n = rename_template(db, payload.category, payload.title, payload.new_title)
    if n == 0:
        raise HTTPException(status_code=404, detail="Saved session not found")
    db.commit()
    return {"renamed": n}


@router.put("/manual-sessions/templates/pin")
def pin_manual_template(payload: TemplatePin, db: Session = Depends(get_db)):
    set_template_pinned(db, payload.category, payload.title, payload.pinned)
    db.commit()
    return {"pinned": payload.pinned}


@router.post("/maintenance/optimize-photos")
def maintenance_optimize_photos(db: Session = Depends(get_db)):
    """Moves inline photos into the shared table so identical photos are stored only once."""
    res = optimize_photos(db)
    db.commit()
    return res


# --- Gym rotation order (Settings) ---
class RotationPayload(BaseModel):
    rotation: List[str] = Field(..., min_length=1, max_length=10)


# --- Fixed training week (Settings): Monday..Sunday -> split or rest ---
class SchedulePayload(BaseModel):
    schedule: Optional[List[Optional[str]]] = Field(None, description="7 entries, Monday..Sunday; null = rest")


class DayPlanPayload(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD")
    splits: Optional[List[str]] = Field(None, description="1-2 gym splits; [] = rest; null = back to the usual week")
    sync_watch: bool = Field(False, description="today only: put the new session on the watch in place of the old one")


class AssistPayload(BaseModel):
    exercise_key: str
    lb: float = Field(..., ge=0, description="lb of machine assistance; 0 = none")


@router.put("/exercises/assist")
def put_exercise_assist(payload: AssistPayload, db: Session = Depends(get_db)):
    """Marks an exercise as machine-assisted (assisted dips...) with that many lb of assistance."""
    from ..workouts.assist import set_assist

    return {"assisted": set_assist(db, payload.exercise_key, payload.lb)}


class AutoPlanPayload(BaseModel):
    auto: bool


@router.get("/settings/auto-plan")
def get_auto_plan(db: Session = Depends(get_db)):
    return {"auto": get_auto(db)}


@router.put("/settings/auto-plan")
def put_auto_plan(payload: AutoPlanPayload, db: Session = Depends(get_db)):
    """Auto: the app places the sessions of the week day by day (runs, fatigue, what is already done)."""
    set_auto(db, payload.auto)
    db.commit()
    return {"auto": payload.auto}


class DayStatusPayload(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD")
    status: Optional[str] = Field(None, description="sick | sore | null")


@router.put("/plan/status")
def put_day_status(payload: DayStatusPayload, db: Session = Depends(get_db)):
    """Sick or sore today: the gym plan and the automatic runs adapt; a sick day is taken off the watch."""
    from ..analytics.day_status import set_status, status_on
    from ..garmin.workout_push import unschedule_day
    from ..running import auto_plan
    from ..running.sessions import remove_from_garmin

    try:
        day = _Date.fromisoformat(payload.date[:10])
        was_sick = status_on(db, day) == "sick"
        set_status(db, day, payload.status)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    out: Dict[str, Any] = {"date": day.isoformat(), "status": payload.status, "watch": None}
    client = None if garmin_service.mock_mode else garmin_service._get_client()
    try:
        if payload.status == "sick" and client is not None:
            out["watch"] = {"gym_removed": unschedule_day(db, client, day), "run_removed": False}
            row = db.query(PlannedRun).filter(PlannedRun.run_date == day).first()
            if row is not None and row.garmin_workout_id:
                remove_from_garmin(client, row.garmin_workout_id, row.garmin_schedule_id)
                row.garmin_workout_id = row.garmin_schedule_id = row.sent_at = None
                db.commit()
                out["watch"]["run_removed"] = True
        if day == local_today():
            out["runs"] = auto_plan.refresh(db, client, day)
            if was_sick and payload.status != "sick" and client is not None:
                # both back on the watch
                out["watch"] = {"run": _push_today_run_safely(db), "gym": _put_gym_on_watch_safely(db, day)}
    except Exception as e:  # what he said is saved even if Garmin doesn't answer
        db.rollback()
        logger.warning(f"Status saved, plans not refreshed: {e}")
        out["warning"] = "Saved, but the watch could not be updated."
    return out


@router.get("/summary/week")
def get_week_report(day: Optional[_Date] = Query(None, alias="date"), db: Session = Depends(get_db)):
    """What was done against the plan, what went up, recovery, and what changes next."""
    from ..analytics.week_report import week_report

    return week_report(db, day or local_today(), local_today())


@router.put("/plan/day")
def put_day_plan(payload: DayPlanPayload, db: Session = Depends(get_db)):
    """What to train on one specific date (e.g. chest + back on Wednesday), on top of the usual week."""
    try:
        day = datetime.strptime(payload.date[:10], "%Y-%m-%d").date()
        saved = set_day_override(db, day, payload.splits)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    out: Dict[str, Any] = {"overrides": saved, "watch": None}
    if payload.sync_watch and day == local_today() and not garmin_service.mock_mode:
        out["watch"] = _put_gym_on_watch_safely(db, day)
    return out


def _put_gym_on_watch_safely(db: Session, day: _Date) -> Dict[str, Any]:
    """The watch gets today's session as the plan has it now (nothing if today is rest). Never raises."""
    from ..garmin.workout_push import unschedule_day

    try:
        if get_today_plan(db, day)["trained_today"]:
            return {"status": "SKIPPED", "message": "Already trained today"}
        client = garmin_service._get_client()
        sent = push_session(db, client, day)
        if sent["status"] == "SKIPPED":  # rest: the session sent this morning goes
            unschedule_day(db, client, day)
            return {"status": "REMOVED"}
        return {"status": sent["status"], "message": sent.get("message"), "workout_name": sent.get("workout_name")}
    except Exception as e:  # the plan is saved even if Garmin doesn't answer
        db.rollback()
        logger.warning(f"Day saved, watch not updated: {e}")
        return {"status": "FAILED", "message": "The watch could not be updated."}


@router.get("/settings/schedule")
def get_week_schedule(db: Session = Depends(get_db)):
    return {
        "schedule": get_schedule(db),
        "weekdays": WEEKDAY_NAMES,
        "available": [{k: s[k] for k in ("key", "label", "short", "emoji")} for s in GYM_SPLITS],
    }


@router.put("/settings/schedule")
def put_week_schedule(payload: SchedulePayload, db: Session = Depends(get_db)):
    try:
        saved = set_schedule(db, payload.schedule)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return {"schedule": saved}


@router.get("/settings/rotation")
def get_gym_rotation(db: Session = Depends(get_db)):
    return {
        "rotation": get_rotation(db),
        "available": [{k: s[k] for k in ("key", "label", "short", "emoji")} for s in GYM_SPLITS],
    }


@router.put("/settings/rotation")
def put_gym_rotation(payload: RotationPayload, db: Session = Depends(get_db)):
    try:
        rotation = set_rotation(db, payload.rotation)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return {"rotation": rotation}


# --- Maintenance: re-apply naming + warm-up detection to all history ---
@router.post("/maintenance/backfill-garmin-metrics")
def backfill_garmin_metrics(
    limit: int = Query(600, ge=10, le=1500),
    wellness_days: int = Query(14, ge=0, le=60),
    db: Session = Depends(get_db),
):
    """
    One-off: fills Training Effect / training load / HR zones... on activities stored
    before those fields existed (one Garmin request), plus the last days of readiness.
    """
    if garmin_service.mock_mode:
        raise HTTPException(status_code=400, detail="Not available in mock mode")
    return _backfill_metrics(db, garmin_service._get_client(), limit, wellness_days)


def _backfill_metrics(db: Session, client, limit: int = 600, wellness_days: int = 14) -> Dict[str, Any]:
    raw = client.get_activities(0, limit) or []
    by_id = {a.garmin_activity_id: a for a in db.query(Activity).all()}
    updated = 0
    for r in raw:
        a = by_id.get(int(r.get("activityId") or 0))
        if a is not None and fill_effort_metrics(a, r):
            updated += 1
    db.commit()
    wellness = sync_wellness(db, client, local_today(), days=wellness_days) if wellness_days else {}
    return {"activities_checked": len(raw), "activities_updated": updated, "wellness_days": len(wellness)}


BACKFILL_META_KEY = "garmin_metrics_backfill_v1"


def _backfill_once_safely(db: Session) -> Dict[str, Any]:
    """The first sync after this feature fills Garmin metrics of all old activities (once)."""
    from ..database.migrations import _get_meta, _set_meta

    if garmin_service.mock_mode or _get_meta(db, BACKFILL_META_KEY) == "1":
        return {"status": "SKIPPED"}
    try:
        out = _backfill_metrics(db, garmin_service._get_client(), limit=600, wellness_days=7)
        _set_meta(db, BACKFILL_META_KEY, "1")
        db.commit()
        return {"status": "OK", **out}
    except Exception as e:
        db.rollback()
        logger.warning(f"metrics backfill failed (will retry next sync): {e}")
        return {"status": "FAILED", "message": str(e)}


@router.post("/maintenance/rebuild-history")
def rebuild_history_endpoint(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    _check_cron_secret(authorization)
    from ..database.migrations import rebuild_history

    stats = rebuild_history(db)
    db.commit()
    return {"status": "OK", **stats}


# --- Exercise media (ExerciseDB GIFs / free-exercise-db photos stored in our DB) ---
class MediaChoiceRequest(BaseModel):
    external_id: str = Field(..., min_length=1, max_length=100)
    source: str = Field("exercisedb", pattern="^(exercisedb|freedb)$")


@router.get("/exercises/{exercise_id}/media")
def get_exercise_media(exercise_id: int, db: Session = Depends(get_db)):
    row = db.query(ExerciseMedia).filter(ExerciseMedia.exercise_id == exercise_id).first()
    if not row or row.status != "OK" or not row.data:
        raise HTTPException(status_code=404, detail="No media for this exercise")
    # URL carries ?v=<updated_at>, so the browser/CDN can cache it forever
    return Response(
        content=row.data,
        media_type=row.content_type or "image/gif",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get("/exercises/{exercise_id}/media/candidates")
def get_media_candidates(
    exercise_id: int,
    q: Optional[str] = Query(None, description="Search text (defaults to the exercise name)"),
    db: Session = Depends(get_db),
):
    ex = db.query(Exercise).filter(Exercise.id == exercise_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Exercise not found")
    if not catalog_status(db)["ready"]:
        raise HTTPException(
            status_code=409,
            detail="The exercise catalog is still loading. Tap 'Download missing animations' in Settings first.",
        )
    return search_candidates(db, q or ex.display_name, limit=12)


@router.put("/exercises/{exercise_id}/media")
def choose_exercise_media(exercise_id: int, payload: MediaChoiceRequest, db: Session = Depends(get_db)):
    ex = db.query(Exercise).filter(Exercise.id == exercise_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Exercise not found")
    try:
        row = set_media_choice(db, ex, payload.external_id, payload.source)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=502, detail=f"Could not download the animation: {e}")
    invalidate_versions()
    return {"image_url": media_path(ex.id, int(row.updated_at.timestamp())), "media": media_info(row)}


@router.post("/exercises/{exercise_id}/media/refresh")
def refresh_exercise_media(exercise_id: int, db: Session = Depends(get_db)):
    """Re-run the automatic match for one exercise (also unlocks a previous manual choice)."""
    ex = db.query(Exercise).filter(Exercise.id == exercise_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Exercise not found")
    row = db.query(ExerciseMedia).filter(ExerciseMedia.exercise_id == ex.id).first()
    if row:
        row.locked = False
    row = ensure_media(db, ex, force=True)
    invalidate_versions()
    return {"media": media_info(row), "image_url": exercise_image(db, ex)}


@router.post("/media/fill")
def fill_media_endpoint(
    max_items: int = Query(6, ge=1, le=40),
    time_budget_s: float = Query(8.0, ge=2.0, le=50.0),
    db: Session = Depends(get_db),
):
    """Loads the catalogs (first time) and fetches demos for exercises without one. Call again while `more` is true."""
    return fill_missing_media(db, max_items=max_items, time_budget_s=time_budget_s)


@router.post("/media/catalog/refresh")
def refresh_catalog_endpoint(
    reset: bool = Query(False, description="Start over (re-download both catalogs)"),
    time_budget_s: float = Query(8.0, ge=2.0, le=50.0),
    db: Session = Depends(get_db),
):
    import time as _time

    return refresh_catalog(db, _time.monotonic() + time_budget_s, reset=reset)


@router.get("/media/status")
def media_status(db: Session = Depends(get_db)):
    rows = {r.exercise_id: r for r in db.query(ExerciseMedia).options(defer(ExerciseMedia.data)).all()}
    out = []
    for ex in db.query(Exercise).order_by(Exercise.display_name.asc()).all():
        r = rows.get(ex.id)
        out.append({
            "exercise_id": ex.id,
            "name": ex.display_name,
            "status": r.status if r else "MISSING",
            "source": r.source if r else None,
            "external_name": r.external_name if r else None,
            "match_score": r.match_score if r else None,
            "locked": r.locked if r else False,
            "message": r.message if r else None,
        })
    return {"catalog": catalog_status(db), "exercises": out}


# --- Injuries: body map, phased return plan, check-ins ---
class InjuryPayload(BaseModel):
    zone: str
    side: Optional[str] = None
    pain_type: str
    severity: str
    note: Optional[str] = Field(None, max_length=300)
    started_on: Optional[_Date] = None  # when it started, if it is logged late


class InjuryCheckinPayload(BaseModel):
    answer: str
    note: Optional[str] = Field(None, max_length=300)


@router.get("/injuries/catalog")
def injuries_catalog():
    from ..injuries.protocol import catalog_payload

    return catalog_payload()


@router.get("/injuries")
def list_injuries(db: Session = Depends(get_db)):
    from ..injuries.protocol import injuries_payload

    return injuries_payload(db, local_today())


def _injury_or_404(db: Session, injury_id: int):
    from ..database.models import Injury

    inj = db.get(Injury, injury_id)
    if inj is None:
        raise HTTPException(status_code=404, detail="Injury not found")
    return inj


@router.post("/injuries")
def create_injury_endpoint(payload: InjuryPayload, db: Session = Depends(get_db)):
    from ..injuries.protocol import create_injury, injuries_payload, injury_dict

    try:
        inj = create_injury(db, payload.zone, payload.side, payload.pain_type, payload.severity, local_today(),
                            payload.note, payload.started_on)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    data = injuries_payload(db, local_today())
    return next((i for i in data["active"] if i["id"] == inj.id), injury_dict(inj, local_today()))


@router.post("/injuries/{injury_id}/checkin")
def injury_checkin_endpoint(injury_id: int, payload: InjuryCheckinPayload, db: Session = Depends(get_db)):
    from ..injuries.protocol import checkin, injuries_payload

    inj = _injury_or_404(db, injury_id)
    try:
        checkin(db, inj, payload.answer, local_today(), payload.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return injuries_payload(db, local_today())


@router.post("/injuries/{injury_id}/resolve")
def resolve_injury_endpoint(injury_id: int, db: Session = Depends(get_db)):
    from ..injuries.protocol import injuries_payload

    inj = _injury_or_404(db, injury_id)
    inj.status, inj.resolved_on, inj.next_checkin = "resolved", local_today(), None
    db.commit()
    return injuries_payload(db, local_today())


@router.delete("/injuries/{injury_id}")
def delete_injury_endpoint(injury_id: int, db: Session = Depends(get_db)):
    from ..injuries.protocol import injuries_payload

    db.delete(_injury_or_404(db, injury_id))
    db.commit()
    return injuries_payload(db, local_today())



# --- Heart-rate / pace targets for runs (while he plans his own runs) ---
class RunTargetSettings(BaseModel):
    enabled: Optional[bool] = None
    pattern: Optional[Dict[str, Optional[str]]] = Field(None, description="weekday 0=Mon..6=Sun -> easy|long|tempo|intervals|recovery|null")


@router.get("/settings/run-targets")
def get_run_target_settings(db: Session = Depends(get_db)):
    from ..running.targets import RUN_TYPES, get_enabled, get_pattern

    return {"enabled": get_enabled(db), "pattern": {str(k): v for k, v in get_pattern(db).items()}, "types": list(RUN_TYPES)}


@router.put("/settings/run-targets")
def put_run_target_settings(payload: RunTargetSettings, db: Session = Depends(get_db)):
    from ..running.targets import get_enabled, get_pattern, set_settings

    try:
        set_settings(db, payload.enabled, {int(k): v for k, v in payload.pattern.items()} if payload.pattern is not None else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.commit()
    return {"enabled": get_enabled(db), "pattern": {str(k): v for k, v in get_pattern(db).items()}}


@router.get("/running/targets")
def running_targets(start: Optional[_Date] = None, end: Optional[_Date] = None, db: Session = Depends(get_db)):
    from ..running.targets import get_enabled, targets_between

    s = start or local_today()
    e = end or (s + timedelta(days=6))
    if (e - s).days > 31:
        raise HTTPException(status_code=400, detail="At most 31 days")
    return {"enabled": get_enabled(db), "targets": targets_between(db, s, e)}



# --- WhatsApp summaries for the coach ---
@router.get("/running/export/activity/{activity_id}")
def export_run(activity_id: int, db: Session = Depends(get_db)):
    from ..running.export import activity_text

    text = activity_text(db, activity_id)
    if text is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return {"text": text}


@router.get("/running/export/week")
def export_run_week(day: Optional[_Date] = Query(None, alias="date"), db: Session = Depends(get_db)):
    from ..running.export import week_text

    return week_text(db, day or local_today())
