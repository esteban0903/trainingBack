"""
Running Analytics & Coach Workload Engine
========================================
Comprehensive running analytics for athletes and coaches:
- Distance category brackets (<3k, 3k, 4k, 5k, 6k, 7k-8k, 10k+)
- Personal records (PRs), best times, best paces, heart rate metrics, cadence, calories
- Weekly & monthly workload progression, peak mileage, and injury risk / overload spike detection
- Complete chronological run history
100% English localization.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from ..database.models import Activity, RunningActivity, RunningSplit


def format_duration(seconds: float) -> str:
    """Formats duration in seconds to M:SS or H:MM:SS."""
    if not seconds or seconds <= 0:
        return "0:00"
    total_sec = int(round(seconds))
    hrs = total_sec // 3600
    rem = total_sec % 3600
    mins = rem // 60
    secs = rem % 60
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def format_pace(pace_sec_km: float) -> str:
    """Formats pace in seconds/km to M:SS/km."""
    if not pace_sec_km or pace_sec_km <= 0 or pace_sec_km > 3600:
        return "-:--"
    m = int(pace_sec_km // 60)
    s = int(round(pace_sec_km % 60))
    if s == 60:
        m += 1
        s = 0
    return f"{m}:{s:02d} /km"


def get_distance_bracket(distance_km: float) -> str:
    """Categorizes distance into standard running brackets."""
    if distance_km < 2.5:
        return "< 3K"
    elif distance_km < 3.5:
        return "3K"
    elif distance_km < 4.5:
        return "4K"
    elif distance_km < 5.5:
        return "5K"
    elif distance_km < 6.5:
        return "6K"
    elif distance_km < 7.5:
        return "7K"
    elif distance_km < 8.5:
        return "8K"
    elif distance_km < 9.5:
        return "9K"
    elif distance_km < 10.5:
        return "10K"
    else:
        return "> 10K"


def get_running_analytics(db: Session) -> Dict[str, Any]:
    """
    Computes comprehensive analytics across all running activities.
    """
    # Fetch all running activities sorted chronologically
    activities = (
        db.query(Activity)
        .join(RunningActivity, Activity.id == RunningActivity.activity_id)
        .order_by(Activity.start_time_local.asc())
        .all()
    )

    if not activities:
        return {
            "summary": {
                "total_runs": 0,
                "total_distance_km": 0.0,
                "total_duration_hours": 0.0,
                "total_calories": 0,
                "all_time_best_pace": None,
                "longest_run_km": 0.0,
                "peak_weekly_km": 0.0,
                "peak_monthly_km": 0.0,
                "workload_status": "NO_DATA",
            },
            "distance_brackets": [],
            "weekly_workload": [],
            "monthly_workload": [],
            "peak_records": {},
            "history": [],
        }

    total_runs = len(activities)
    total_distance_km = 0.0
    total_duration_sec = 0.0
    total_calories = 0
    longest_run_km = 0.0
    longest_run_activity = None
    all_time_fastest_pace_sec = float("inf")
    all_time_fastest_run = None

    # Groupings
    bracket_runs = defaultdict(list)
    weekly_runs = defaultdict(list)
    monthly_runs = defaultdict(list)
    history_items = []

    for act in activities:
        run = act.running
        dist_km = (run.distance_meters / 1000.0) if run and run.distance_meters else 0.0
        dur_sec = act.duration_seconds or 0.0
        pace_sec = run.average_pace_sec_km if run and run.average_pace_sec_km > 0 else (
            (dur_sec / dist_km) if dist_km > 0 else 0.0
        )
        cals = act.calories or 0
        avg_hr = act.average_hr
        max_hr = act.max_hr
        cadence = run.avg_cadence if run else None
        elevation = run.elevation_gain if run else None
        bracket = get_distance_bracket(dist_km)

        total_distance_km += dist_km
        total_duration_sec += dur_sec
        total_calories += cals

        if dist_km > longest_run_km:
            longest_run_km = dist_km
            longest_run_activity = act

        if 60 < pace_sec < all_time_fastest_pace_sec and dist_km >= 2.0:
            all_time_fastest_pace_sec = pace_sec
            all_time_fastest_run = act

        # History Item
        history_items.append({
            "id": act.id,
            "garmin_activity_id": act.garmin_activity_id,
            "name": act.activity_name,
            "date": act.start_time_local.strftime("%Y-%m-%d"),
            "date_formatted": act.start_time_local.strftime("%b %d, %Y"),
            "time": act.start_time_local.strftime("%I:%M %p"),
            "distance_km": round(dist_km, 2),
            "distance_bracket": bracket,
            "duration_seconds": dur_sec,
            "duration_formatted": format_duration(dur_sec),
            "pace_sec_km": round(pace_sec, 1),
            "pace_formatted": format_pace(pace_sec),
            "average_hr": avg_hr,
            "max_hr": max_hr,
            "cadence": round(cadence, 0) if cadence else None,
            "elevation_gain_m": round(elevation, 1) if elevation else None,
            "calories": cals,
        })

        # Append to bracket
        bracket_runs[bracket].append({
            "act": act,
            "dist_km": dist_km,
            "dur_sec": dur_sec,
            "pace_sec": pace_sec,
            "avg_hr": avg_hr,
            "cadence": cadence,
            "calories": cals,
        })

        # Append to week (Monday of the week)
        act_date = act.start_time_local.date()
        week_monday = act_date - timedelta(days=act_date.weekday())
        weekly_runs[week_monday.isoformat()].append((act, dist_km, dur_sec))

        # Append to month (YYYY-MM)
        month_key = act_date.strftime("%Y-%m")
        monthly_runs[month_key].append((act, dist_km, dur_sec, pace_sec, avg_hr))

    # --- 1. Process Distance Brackets & PRs ---
    standard_bracket_order = ["< 3K", "3K", "4K", "5K", "6K", "7K", "8K", "9K", "10K", "> 10K"]
    bracket_results = []

    for b_name in standard_bracket_order:
        items = bracket_runs.get(b_name, [])
        if not items:
            continue

        b_count = len(items)
        b_total_km = sum(i["dist_km"] for i in items)
        
        # Best time (PR) for this bracket
        best_time_item = min(items, key=lambda x: x["dur_sec"])
        # Best pace for this bracket
        valid_paces = [i for i in items if i["pace_sec"] > 60]
        best_pace_item = min(valid_paces, key=lambda x: x["pace_sec"]) if valid_paces else best_time_item

        valid_hrs = [i["avg_hr"] for i in items if i["avg_hr"]]
        avg_hr = int(round(sum(valid_hrs) / len(valid_hrs))) if valid_hrs else None

        valid_cadences = [i["cadence"] for i in items if i["cadence"]]
        avg_cadence = int(round(sum(valid_cadences) / len(valid_cadences))) if valid_cadences else None

        valid_cals = [i["calories"] for i in items if i["calories"]]
        avg_cals = int(round(sum(valid_cals) / len(valid_cals))) if valid_cals else None

        # Sorted runs in this bracket (fastest pace first, tie-break by duration)
        sorted_bracket_items = sorted(
            items,
            key=lambda x: (x["pace_sec"] if x["pace_sec"] > 0 else float("inf"), x["dur_sec"])
        )
        bracket_runs_list = []
        for rank_idx, item in enumerate(sorted_bracket_items, 1):
            act_obj = item["act"]
            bracket_runs_list.append({
                "rank": rank_idx,
                "id": act_obj.id,
                "garmin_activity_id": act_obj.garmin_activity_id,
                "name": act_obj.activity_name,
                "date": act_obj.start_time_local.strftime("%Y-%m-%d"),
                "date_formatted": act_obj.start_time_local.strftime("%b %d, %Y"),
                "time": act_obj.start_time_local.strftime("%I:%M %p"),
                "distance_km": round(item["dist_km"], 2),
                "duration_seconds": item["dur_sec"],
                "duration_formatted": format_duration(item["dur_sec"]),
                "pace_sec_km": round(item["pace_sec"], 1),
                "pace_formatted": format_pace(item["pace_sec"]),
                "average_hr": item["avg_hr"],
                "max_hr": act_obj.max_hr,
                "cadence": round(item["cadence"], 0) if item["cadence"] else None,
                "elevation_gain_m": round(act_obj.running.elevation_gain, 1) if (act_obj.running and act_obj.running.elevation_gain) else None,
                "calories": item["calories"],
                "is_pr": (act_obj.id == best_pace_item["act"].id or act_obj.id == best_time_item["act"].id),
            })

        bracket_results.append({
            "bracket": b_name,
            "runs_count": b_count,
            "total_km": round(b_total_km, 2),
            "best_time_seconds": best_time_item["dur_sec"],
            "best_time_formatted": format_duration(best_time_item["dur_sec"]),
            "best_time_date": best_time_item["act"].start_time_local.strftime("%b %d, %Y"),
            "best_time_activity_id": best_time_item["act"].id,
            "best_pace_sec_km": round(best_pace_item["pace_sec"], 1),
            "best_pace_formatted": format_pace(best_pace_item["pace_sec"]),
            "best_pace_date": best_pace_item["act"].start_time_local.strftime("%b %d, %Y"),
            "best_pace_activity_id": best_pace_item["act"].id,
            "average_hr": avg_hr,
            "average_cadence": avg_cadence,
            "average_calories": avg_cals,
            "runs": bracket_runs_list,
        })

    # --- 2. Process Weekly Workload & Overload Spike Detection ---
    sorted_week_starts = sorted(weekly_runs.keys())
    weekly_workload = []
    peak_weekly_km = 0.0
    peak_week_label = ""
    km_by_week = {k: sum(r[1] for r in v) for k, v in weekly_runs.items()}

    for week_iso in sorted_week_starts:
        runs_in_week = weekly_runs[week_iso]
        w_monday = date.fromisoformat(week_iso)
        w_sunday = w_monday + timedelta(days=6)
        w_km = round(sum(r[1] for r in runs_in_week), 2)
        w_dur_min = round(sum(r[2] for r in runs_in_week) / 60.0, 1)
        w_count = len(runs_in_week)

        if w_km > peak_weekly_km:
            peak_weekly_km = w_km
            peak_week_label = f"{w_monday.strftime('%b %d')} - {w_sunday.strftime('%b %d, %Y')}"

        # Against his usual level: the mean of the 4 calendar weeks before (weeks off count as 0).
        # One light week no longer turns a normal one into "overload".
        change_pct = None
        overload_flag = "SAFE"
        before = [km_by_week.get((w_monday - timedelta(days=7 * i)).isoformat(), 0.0) for i in range(1, 5)]
        usual = sum(before) / 4
        if usual > 0:
            change_pct = round((w_km - usual) / usual * 100.0, 1)
            if w_km > max(before) and change_pct > 50.0:
                overload_flag = "SPIKE"
            elif w_km > max(before) and change_pct > 25.0:
                overload_flag = "MODERATE"
            elif change_pct < -20.0:
                overload_flag = "REDUCED"

        weekly_workload.append({
            "week_start": week_iso,
            "week_end": w_sunday.isoformat(),
            "week_label": f"{w_monday.strftime('%b %d')} - {w_sunday.strftime('%b %d')}",
            "distance_km": w_km,
            "runs_count": w_count,
            "total_minutes": w_dur_min,
            "volume_change_pct": change_pct,
            "overload_flag": overload_flag,
            "year": w_monday.year,
            "month_key": w_monday.strftime("%Y-%m"),
            "month_name": w_monday.strftime("%B"),
            "month_short": w_monday.strftime("%b"),
        })

    # --- 3. Process Monthly Workload ---
    sorted_months = sorted(monthly_runs.keys())
    monthly_workload = []
    peak_monthly_km = 0.0
    peak_month_label = ""

    for m_key in sorted_months:
        m_runs = monthly_runs[m_key]
        m_date = datetime.strptime(m_key, "%Y-%m").date()
        m_km = round(sum(r[1] for r in m_runs), 2)
        m_dur_hours = round(sum(r[2] for r in m_runs) / 3600.0, 1)
        m_count = len(m_runs)

        if m_km > peak_monthly_km:
            peak_monthly_km = m_km
            peak_month_label = m_date.strftime("%B %Y")

        valid_m_paces = [r[3] for r in m_runs if r[3] > 60]
        avg_m_pace = round(sum(valid_m_paces) / len(valid_m_paces), 1) if valid_m_paces else 0.0

        valid_m_hrs = [r[4] for r in m_runs if r[4]]
        avg_m_hr = int(round(sum(valid_m_hrs) / len(valid_m_hrs))) if valid_m_hrs else None

        monthly_workload.append({
            "month_key": m_key,
            "month_label": m_date.strftime("%B %Y"),
            "month_short": m_date.strftime("%b"),
            "year": m_date.year,
            "month_num": m_date.month,
            "distance_km": m_km,
            "runs_count": m_count,
            "total_hours": m_dur_hours,
            "avg_pace_formatted": format_pace(avg_m_pace),
            "average_hr": avg_m_hr,
        })

    # Workload Status Assessment for Coach (based on last 4 weeks)
    recent_weeks = weekly_workload[-4:] if len(weekly_workload) >= 4 else weekly_workload
    recent_spikes = sum(1 for w in recent_weeks if w["overload_flag"] == "SPIKE")
    if recent_spikes >= 2:
        workload_status = "HIGH_INJURY_RISK"
    elif recent_spikes == 1:
        workload_status = "MODERATE_OVERLOAD"
    else:
        workload_status = "BALANCED_PROGRESSION"

    return {
        "summary": {
            "total_runs": total_runs,
            "total_distance_km": round(total_distance_km, 2),
            "total_duration_hours": round(total_duration_sec / 3600.0, 1),
            "total_calories": total_calories,
            "all_time_best_pace": format_pace(all_time_fastest_pace_sec) if all_time_fastest_pace_sec < float("inf") else None,
            "all_time_best_pace_activity_id": all_time_fastest_run.id if all_time_fastest_run else None,
            "longest_run_km": round(longest_run_km, 2),
            "longest_run_activity_id": longest_run_activity.id if longest_run_activity else None,
            "longest_run_date": longest_run_activity.start_time_local.strftime("%b %d, %Y") if longest_run_activity else None,
            "peak_weekly_km": peak_weekly_km,
            "peak_week_label": peak_week_label,
            "peak_monthly_km": peak_monthly_km,
            "peak_month_label": peak_month_label,
            "workload_status": workload_status,
        },
        "distance_brackets": bracket_results,
        "weekly_workload": weekly_workload,
        "monthly_workload": monthly_workload,
        "history": list(reversed(history_items)),  # Newest runs first
    }
