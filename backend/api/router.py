"""
FastAPI REST API Endpoints
==========================
Clean, structured endpoints for Dashboard, Calendar, Running Details,
Strength Details (with automatic last_valid_session comparison),
Exercises, Custom Metadata, History, and Recommendations.
"""

import os
import urllib.parse
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..analytics.progression import (
    analyze_progression,
    get_exercise_history_by_week,
    get_last_valid_exercise_session,
)
from ..analytics.monthly_summary import get_monthly_calendar
from ..analytics.weekly_summary import get_weekly_calendar
from ..analytics.running_analytics import get_running_analytics
from ..database.models import (
    Activity,
    Exercise,
    ExerciseMetadata,
    RunningActivity,
    RunningSplit,
    StrengthExercise,
    StrengthWorkout,
    SyncLog,
)
from ..database.session import get_db
from ..garmin.service import garmin_service
from ..recommendations.engine import (
    generate_exercise_recommendation,
    get_all_recommendations,
)

def resolve_image(ex_name: str, current_img: Optional[str] = None) -> Optional[str]:
    """Returns the explicit image_url or automatically discovers matching image from pictures folder."""
    if current_img:
        return current_img
    # Look for pictures in root pictures directory
    pictures_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "pictures"))
    if os.path.exists(pictures_dir):
        target = ex_name.lower().replace("-", " ").replace("_", " ").strip()
        for f in os.listdir(pictures_dir):
            base, ext = os.path.splitext(f)
            if ext.lower() in [".png", ".jpg", ".jpeg", ".webp", ".svg"]:
                clean_base = base.lower().replace("-", " ").replace("_", " ").strip()
                if clean_base == target:
                    return f"/pictures/{urllib.parse.quote(f)}"
    return None

router = APIRouter()


# --- Pydantic Schemas ---
class SyncRequest(BaseModel):
    start_date: Optional[str] = None
    limit: Optional[int] = 100


class UpdateMetadataRequest(BaseModel):
    muscle_group: str
    image_url: Optional[str] = None
    notes: Optional[str] = None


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
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/sync")
@router.get("/sync/cron")
def trigger_sync_get(
    start_date: Optional[str] = Query(None, description="ISO date YYYY-MM-DD"),
    limit: Optional[int] = Query(100, description="Max activities to fetch"),
    db: Session = Depends(get_db)
):
    """Cron-compatible GET endpoint for automated daily synchronization (e.g. Vercel Cron)."""
    try:
        res = garmin_service.sync_activities(
            db,
            start_date_str=start_date,
            limit=limit or 100
        )
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
@router.get("/activities/{activity_id}")
def get_activity_detail(activity_id: int, db: Session = Depends(get_db)):
    act = db.query(Activity).filter(Activity.id == activity_id).first()
    if not act:
        raise HTTPException(status_code=404, detail="Activity not found")

    base_data = {
        "id": act.id,
        "garmin_activity_id": act.garmin_activity_id,
        "name": act.activity_name,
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

        for se in s.exercises:
            # Automatic comparison with last valid session!
            prev_session = get_last_valid_exercise_session(
                db=db,
                exercise_id=se.exercise_id,
                before_datetime=act.start_time_local,
                exclude_exercise_instance_id=se.id
            )
            progression = analyze_progression(current=se, previous=prev_session)

            sets_data = []
            for item in se.sets:
                rest_min = round(item.rest_seconds / 60.0, 1) if item.rest_seconds else None
                dur_min = round(item.duration_seconds / 60.0, 1) if item.duration_seconds else None
                sets_data.append({
                    "set_order": item.set_order,
                    "set_type": item.set_type,
                    "reps": item.reps,
                    "weight_lb": item.weight_kg,
                    "weight_kg": item.weight_kg,
                    "duration_seconds": item.duration_seconds,
                    "duration_minutes": dur_min,
                    "rest_seconds": item.rest_seconds,
                    "rest_minutes": rest_min,
                })

            muscle_grp = se.exercise.metadata_info.muscle_group if se.exercise.metadata_info else "Other"
            raw_img = se.exercise.metadata_info.image_url if se.exercise.metadata_info and se.exercise.metadata_info.image_url else se.exercise.image_url
            img_url = resolve_image(se.exercise.display_name, raw_img)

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

    result = []
    for ex in exercises:
        # Check sessions count
        sessions_count = db.query(StrengthExercise).filter(StrengthExercise.exercise_id == ex.id).count()
        if sessions_count == 0:
            continue

        meta = ex.metadata_info
        raw_img = meta.image_url if meta and meta.image_url else ex.image_url
        img_url = resolve_image(ex.display_name, raw_img)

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
    raw_img = meta.image_url if meta and meta.image_url else ex.image_url
    img_url = resolve_image(ex.display_name, raw_img)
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


