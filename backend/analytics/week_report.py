"""
Weekly summary
==============
What he did against what was planned, what went up, how he recovered, and what changes next.
"""

from datetime import date, datetime, time, timedelta
from statistics import mean
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..database.memo import reads_once
from ..database.models import Activity, DailyWellness, PlannedRun
from ..recommendations.engine import _session_summary, recent_sessions_many
from ..running.auto_plan import build_plan, get_enabled
from ..running.effort import analyze_many
from ..workouts.assist import get_assist
from ..workouts.naming import meta_for, parts_of
from .day_status import get_all
from .plan import get_rotation, get_schedule


def _km(a: Activity) -> float:
    return ((a.running.distance_meters if a.running else 0) or 0) / 1000


def _progress(db: Session, gym: List[Activity], end: datetime) -> List[Dict[str, Any]]:
    """Exercises of the week against the previous time each one was done."""
    ids = {se.exercise_id: se.exercise for a in gym if a.strength for se in a.strength.exercises}
    if not ids:
        return []
    start = min(a.start_time_local for a in gym)
    assisted = get_assist(db)
    out = []
    for ex_id, rows in recent_sessions_many(db, list(ids), before=end, limit=12).items():
        now = next(((s, w) for s, w in rows if w >= start), None)
        before = next(((s, w) for s, w in rows if w < start), None)
        if not now or not before:
            continue
        a, b = _session_summary(*now), _session_summary(*before)
        ex = ids[ex_id]
        weight = round(a["weight"] - b["weight"], 1) if ex.name.upper() not in assisted else 0.0
        reps = sum(a["reps_at_top"]) - sum(b["reps_at_top"]) if a["weight"] == b["weight"] and len(a["reps_at_top"]) == len(b["reps_at_top"]) else 0
        if not weight and not reps:
            continue
        out.append({"exercise_id": ex_id, "name": ex.display_name, "weight": a["weight"], "reps": a["reps_at_top"],
                    "weight_change": weight, "reps_change": reps, "up": weight > 0 or (weight == 0 and reps > 0)})
    return sorted(out, key=lambda x: (not x["up"], -x["weight_change"], -x["reps_change"]))


def _wellness(rows: List[DailyWellness]) -> Dict[str, Optional[float]]:
    def avg(vals, digits=0):
        vals = [v for v in vals if v is not None]
        return round(mean(vals), digits) if len(vals) >= 2 else None

    return {
        "sleep_hours": avg([r.sleep_seconds / 3600 if r.sleep_seconds else None for r in rows], 1),
        "hrv": avg([r.hrv_last_night for r in rows]),
        "resting_hr": avg([r.resting_hr for r in rows]),
        "readiness": avg([r.readiness_score for r in rows]),
    }


@reads_once
def week_report(db: Session, day: date, today: Optional[date] = None) -> Dict[str, Any]:
    today = today or date.today()
    monday = day - timedelta(days=day.weekday())
    sunday, prev_monday = monday + timedelta(days=6), monday - timedelta(days=7)
    end = datetime.combine(sunday + timedelta(days=1), time.min)
    acts = (db.query(Activity)
            .filter(Activity.start_time_local >= datetime.combine(prev_monday, time.min), Activity.start_time_local < end)
            .order_by(Activity.start_time_local).all())

    def of(kind: str, first: date, last: date) -> List[Activity]:
        return [a for a in acts if a.activity_type == kind and first <= a.start_time_local.date() <= last]

    # a week still going on is compared with the same days of the week before
    current = monday <= today <= sunday
    prev_last = prev_monday + timedelta(days=(today - monday).days if current else 6)
    gym, gym_prev = of("STRENGTH_TRAINING", monday, sunday), of("STRENGTH_TRAINING", prev_monday, prev_last)
    runs, runs_prev = of("RUNNING", monday, sunday), of("RUNNING", prev_monday, prev_last)

    schedule = get_schedule(db)
    planned_splits = list(dict.fromkeys(k for k in schedule if k)) if schedule else get_rotation(db)
    done_splits = {p for a in gym for p in parts_of(a.workout_split)}

    from .run_plan import planned_run_dict

    status = {k: v for k, v in get_all(db).items() if monday.isoformat() <= k <= sunday.isoformat()}
    plans = [planned_run_dict(p) for p in db.query(PlannedRun)
             .filter(PlannedRun.run_date >= monday, PlannedRun.run_date <= sunday).order_by(PlannedRun.run_date)]
    effort = analyze_many(db, runs) if runs else {}
    ran = {}
    for a in runs:
        ran.setdefault(a.start_time_local.date().isoformat(), []).append(a)
    run_days = []
    for iso in sorted({p["date"] for p in plans} | set(ran)):
        p = next((x for x in plans if x["date"] == iso), None)
        goal = ((p or {}).get("session") or {}).get("distance_km")
        done = round(sum(_km(a) for a in ran.get(iso, [])), 1)
        run_days.append({
            "date": iso, "planned_km": goal, "km": done,
            "effort": effort[ran[iso][-1].id]["effort"] if iso in ran else None,
            "state": "done" if done else "sick" if status.get(iso) == "sick" else "missed" if iso < today.isoformat() else "to_do",
        })

    wellness = db.query(DailyWellness).filter(DailyWellness.day >= prev_monday, DailyWellness.day <= sunday).all()
    progress = _progress(db, gym, end)

    upcoming = None
    if sunday >= today and get_enabled(db):
        plan = build_plan(db, today)
        upcoming = {k: plan[k] for k in ("from", "mode", "week_km", "reasons")}
        upcoming["runs"] = [{"date": s["date"], "title": s["title"], "km": s["distance_km"]} for s in plan["sessions"]]

    volume = lambda items: round(sum((a.strength.total_volume_kg if a.strength else 0) or 0 for a in items))
    return {
        "week_start": monday.isoformat(), "week_end": sunday.isoformat(), "is_current": current,
        "gym": {
            "done": len([k for k in planned_splits if k in done_splits]), "planned": len(planned_splits),
            "sessions": [{"key": k, "label": meta_for(k)["short"], "emoji": meta_for(k)["emoji"], "done": k in done_splits}
                         for k in planned_splits],
            "volume_lb": volume(gym), "volume_prev_lb": volume(gym_prev),
        },
        "running": {
            "km": round(sum(_km(a) for a in runs), 1), "km_prev": round(sum(_km(a) for a in runs_prev), 1),
            "planned_km": round(sum(d["planned_km"] or 0 for d in run_days), 1), "runs": len(runs), "days": run_days,
        },
        "progress": progress,
        "recovery": {"now": _wellness([w for w in wellness if w.day >= monday]),
                     "before": _wellness([w for w in wellness if w.day < monday])},
        "status_days": status,
        "next": upcoming,
    }
