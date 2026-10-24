"""
Weekly Calendar & Summary Analytics
===================================
Builds the core Week View (Monday to Sunday) accommodating multiple workouts
per day, running metrics, gym days, and weekly aggregations.
100% English localization.
"""

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from ..database.models import Activity, RunningActivity, StrengthWorkout
from .manual import manual_sessions_between, to_calendar_item


def get_week_range(target_date: date) -> tuple[datetime, datetime]:
    """Returns (monday_00:00:00, sunday_23:59:59) for target_date."""
    monday = target_date - timedelta(days=target_date.weekday())
    sunday = monday + timedelta(days=6)
    start_dt = datetime.combine(monday, datetime.min.time())
    end_dt = datetime.combine(sunday, datetime.max.time())
    return start_dt, end_dt


def get_weekly_calendar(
    db: Session,
    target_date: Optional[date] = None,
    activity_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Returns calendar data for the week (Monday - Sunday) of target_date.
    Organizes daily activities and computes aggregate weekly cards.
    Supports filtering by activity_type ('all', 'running', 'gym').
    """
    if target_date is None:
        target_date = date.today()

    start_dt, end_dt = get_week_range(target_date)
    week_monday = start_dt.date()
    week_sunday = end_dt.date()

    activities = (
        db.query(Activity)
        .filter(Activity.start_time_local >= start_dt)
        .filter(Activity.start_time_local <= end_dt)
        .order_by(Activity.start_time_local.asc())
        .all()
    )

    day_names_en = [
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
    ]

    # Initialize 7 days
    days_map = {}
    for i in range(7):
        current_day = week_monday + timedelta(days=i)
        days_map[current_day.isoformat()] = {
            "date": current_day.isoformat(),
            "day_name": day_names_en[i],
            "day_number": current_day.day,
            "is_today": current_day == date.today(),
            "activities": [],
        }

    total_duration_sec = 0.0
    total_calories = 0
    running_km = 0.0
    running_count = 0
    gym_volume_kg = 0.0
    gym_count = 0
    gym_dates = set()

    normalized_filter = (activity_type or "all").lower().strip()

    for act in activities:
        act_date_str = act.start_time_local.date().isoformat()
        total_duration_sec += act.duration_seconds
        total_calories += (act.calories or 0)

        act_dict = {
            "id": act.id,
            "garmin_activity_id": act.garmin_activity_id,
            "name": act.activity_name,
            "type": act.activity_type,
            "split": act.workout_split,
            "start_time": act.start_time_local.strftime("%H:%M"),
            "duration_minutes": round(act.duration_seconds / 60.0, 1),
            "calories": act.calories,
            "average_hr": act.average_hr,
            "details": None,
        }

        if act.activity_type == "RUNNING" and act.running:
            running_count += 1
            dist_km = round(act.running.distance_meters / 1000.0, 2)
            running_km += dist_km
            pace_sec = act.running.average_pace_sec_km
            pace_str = f"{int(pace_sec // 60)}:{int(pace_sec % 60):02d} /km" if pace_sec > 0 else "N/A"
            act_dict["details"] = {
                "distance_km": dist_km,
                "pace": pace_str,
                "elevation_gain": act.running.elevation_gain,
            }
        elif act.activity_type == "STRENGTH_TRAINING" and act.strength:
            gym_count += 1
            gym_dates.add(act.start_time_local.date())
            gym_volume_kg += act.strength.total_volume_kg
            act_dict["details"] = {
                "total_volume_kg": act.strength.total_volume_kg,
                "total_volume_lb": act.strength.total_volume_kg,
                "total_sets": act.strength.total_sets_count,
                "exercise_count": act.strength.exercise_count,
            }

        # Apply activity filter to day cells
        include_activity = True
        if normalized_filter == "running" and act.activity_type != "RUNNING":
            include_activity = False
        elif normalized_filter in ("gym", "strength", "strength_training") and act.activity_type != "STRENGTH_TRAINING":
            include_activity = False
        elif normalized_filter in ("manual", "therapy"):
            include_activity = False

        if include_activity and act_date_str in days_map:
            days_map[act_date_str]["activities"].append(act_dict)

    # Manual sessions (therapy / strengthening / mobility)
    manual_count = 0
    manual_minutes = 0.0
    if normalized_filter in ("all", "manual", "therapy"):
        for m, has_photo in manual_sessions_between(db, week_monday, week_sunday):
            key = m.session_date.isoformat()
            if key in days_map:
                days_map[key]["activities"].append(to_calendar_item(m, has_photo))
                manual_count += 1
                manual_minutes += float(m.duration_minutes or 0)
        for d in days_map.values():
            d["activities"].sort(key=lambda a: a.get("start_time") or "99:99")

    prev_week = (week_monday - timedelta(days=7)).isoformat()
    next_week = (week_monday + timedelta(days=7)).isoformat()

    # sessions pasted in Run plan that are still to run
    from .run_plan import planned_sessions_by_day

    for day_str, planned in planned_sessions_by_day(db, week_monday, week_sunday).items():
        day = days_map.get(day_str)
        if day is not None and not any(a.get("type") == "RUNNING" for a in day["activities"]):
            day["planned_run"] = planned

    return {
        "week_label": f"{week_monday.strftime('%b %d')} - {week_sunday.strftime('%b %d, %Y')}",
        "week_start": week_monday.isoformat(),
        "week_end": week_sunday.isoformat(),
        "prev_week_date": prev_week,
        "next_week_date": next_week,
        "is_current_week": week_monday <= date.today() <= week_sunday,
        "summary": {
            "total_workouts": len(activities) + manual_count,
            "manual_sessions": manual_count,
            "running_workouts": running_count,
            "running_km": round(running_km, 2),
            "gym_workouts": gym_count,
            "gym_days": len(gym_dates),
            "gym_volume_kg": round(gym_volume_kg, 1),
            "gym_volume_lb": round(gym_volume_kg, 1),
            "total_minutes": round(total_duration_sec / 60.0 + manual_minutes, 1),
            "total_hours": round((total_duration_sec / 60.0 + manual_minutes) / 60.0, 1),
            "total_calories": total_calories,
        },
        "days": list(days_map.values()),
    }
