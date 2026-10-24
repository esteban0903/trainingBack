"""
Monthly Calendar & Summary Analytics
====================================
Builds the complete Month View (Monday to Sunday grid) accommodating multiple
workouts per day, running distance, gym days, and monthly aggregations.
100% English localization.
"""

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from ..database.models import Activity, RunningActivity, StrengthWorkout
from .manual import manual_sessions_between, to_calendar_item


def get_monthly_calendar(
    db: Session,
    target_date: Optional[date] = None,
    activity_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Returns calendar data for the entire month of target_date.
    Organizes daily activities into weeks (Monday - Sunday grid)
    and computes aggregate monthly cards (running km, gym days, total workouts).
    Supports filtering by activity_type ('all', 'running', 'gym').
    """
    if target_date is None:
        target_date = date.today()

    first_day_of_month = target_date.replace(day=1)
    # Next month first day
    if first_day_of_month.month == 12:
        next_month_first = first_day_of_month.replace(year=first_day_of_month.year + 1, month=1)
    else:
        next_month_first = first_day_of_month.replace(month=first_day_of_month.month + 1)
    last_day_of_month = next_month_first - timedelta(days=1)

    # Grid start: Monday of the week containing first_day_of_month
    grid_start = first_day_of_month - timedelta(days=first_day_of_month.weekday())
    # Grid end: Sunday of the week containing last_day_of_month
    grid_end = last_day_of_month + timedelta(days=(6 - last_day_of_month.weekday()))

    start_dt = datetime.combine(grid_start, datetime.min.time())
    end_dt = datetime.combine(grid_end, datetime.max.time())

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

    # Map activities by date string
    activities_by_date: Dict[str, List[Dict[str, Any]]] = {}
    
    total_duration_sec = 0.0
    total_calories = 0
    running_km = 0.0
    running_count = 0
    gym_volume_kg = 0.0
    gym_count = 0
    gym_dates = set()
    month_activities_count = 0

    normalized_filter = (activity_type or "all").lower().strip()

    for act in activities:
        act_date = act.start_time_local.date()
        act_date_str = act_date.isoformat()
        is_in_target_month = (first_day_of_month <= act_date <= last_day_of_month)

        if is_in_target_month:
            month_activities_count += 1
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
            dist_km = round(act.running.distance_meters / 1000.0, 2)
            if is_in_target_month:
                running_count += 1
                running_km += dist_km
            pace_sec = act.running.average_pace_sec_km
            pace_str = f"{int(pace_sec // 60)}:{int(pace_sec % 60):02d} /km" if pace_sec > 0 else "N/A"
            act_dict["details"] = {
                "distance_km": dist_km,
                "pace": pace_str,
                "elevation_gain": act.running.elevation_gain,
            }
        elif act.activity_type == "STRENGTH_TRAINING" and act.strength:
            if is_in_target_month:
                gym_count += 1
                gym_dates.add(act_date)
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

        if include_activity:
            if act_date_str not in activities_by_date:
                activities_by_date[act_date_str] = []
            activities_by_date[act_date_str].append(act_dict)

    # Manual sessions (therapy / strengthening / mobility)
    manual_count = 0
    manual_minutes = 0.0
    if normalized_filter in ("all", "manual", "therapy"):
        for m, has_photo in manual_sessions_between(db, grid_start, grid_end):
            key = m.session_date.isoformat()
            activities_by_date.setdefault(key, []).append(to_calendar_item(m, has_photo))
            if first_day_of_month <= m.session_date <= last_day_of_month:
                manual_count += 1
                manual_minutes += float(m.duration_minutes or 0)
        for items in activities_by_date.values():
            items.sort(key=lambda a: a.get("start_time") or "99:99")

    # Build weeks grid
    weeks = []
    current_day = grid_start
    today = date.today()

    from .run_plan import planned_sessions_by_day

    planned_by_day = planned_sessions_by_day(db, current_day, grid_end)
    while current_day <= grid_end:
        current_week_days = []
        for i in range(7):
            day_str = current_day.isoformat()
            current_week_days.append({
                "date": day_str,
                "day_number": current_day.day,
                "day_name": day_names_en[i],
                "is_current_month": (current_day.month == first_day_of_month.month),
                "is_today": (current_day == today),
                "activities": activities_by_date.get(day_str, []),
                "planned_run": planned_by_day.get(day_str)
                if not any(a.get("type") == "RUNNING" for a in activities_by_date.get(day_str, [])) else None,
            })
            current_day += timedelta(days=1)
        weeks.append(current_week_days)

    prev_month_date = (first_day_of_month - timedelta(days=1)).replace(day=1).isoformat()
    next_month_date = next_month_first.isoformat()

    return {
        "month_label": first_day_of_month.strftime("%B %Y"),
        "year": first_day_of_month.year,
        "month": first_day_of_month.month,
        "first_day": first_day_of_month.isoformat(),
        "last_day": last_day_of_month.isoformat(),
        "prev_month_date": prev_month_date,
        "next_month_date": next_month_date,
        "is_current_month": (first_day_of_month.year == today.year and first_day_of_month.month == today.month),
        "summary": {
            "total_workouts": month_activities_count + manual_count,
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
        "weeks": weeks,
    }

