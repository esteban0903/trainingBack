"""
Pasted running sessions: save into the run plan and send to the watch
=====================================================================
* preview(text): parses the pasted week (nothing is saved).
* save_sessions(text): stores each session in planned_runs (one per day; the
  gym planner uses its kind to adjust leg/glute loads).
* send_session(date): creates the Garmin running workout (or updates the one
  created before for that day) and schedules it on that date.
* "auto_send_running" (app_meta) decides whether saving also sends.
"""

import json
import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from ..database.models import AppMeta, PlannedRun
from .workout_text import parse_week, session_from_dict, session_to_dict, to_garmin_workout

logger = logging.getLogger("running.sessions")

AUTO_SEND_KEY = "auto_send_running"


# ------------------------------------------------------------------ settings
def get_auto_send(db: Session) -> bool:
    row = db.get(AppMeta, AUTO_SEND_KEY)
    return bool(row and row.value == "true")


def set_auto_send(db: Session, value: bool) -> None:
    row = db.get(AppMeta, AUTO_SEND_KEY)
    if row is None:
        db.add(AppMeta(key=AUTO_SEND_KEY, value="true" if value else "false"))
    else:
        row.value = "true" if value else "false"
    db.commit()


# ------------------------------------------------------------------ parse / save
def preview(text: str, today: Optional[date] = None) -> Dict[str, Any]:
    sessions = [session_to_dict(s) for s in parse_week(text, today)]
    dates = [s["date"] for s in sessions if s["date"]]
    dupes = sorted({d for d in dates if dates.count(d) > 1})
    for s in sessions:
        if s["date"] in dupes:
            s["errors"].append({"line": None, "message": f"Two sessions on {s['date']}: only one run per day is supported"})
            s["ok"] = False
    return {"sessions": sessions, "ok": bool(sessions) and all(s["ok"] for s in sessions)}


def save_sessions(db: Session, text: str, today: Optional[date] = None) -> List[PlannedRun]:
    """All-or-nothing: raises ValueError with the errors if any session is wrong."""
    result = preview(text, today)
    if not result["ok"]:
        problems = [f"{s['title']}: {e['message']}" for s in result["sessions"] for e in s["errors"]]
        raise ValueError("; ".join(problems) or "Nothing to save")
    rows = []
    for s in result["sessions"]:
        d = date.fromisoformat(s["date"])
        row = db.query(PlannedRun).filter(PlannedRun.run_date == d).first()
        if row is None:
            row = PlannedRun(run_date=d)
            db.add(row)
        stored = {k: s[k] for k in ("date", "title", "kind", "steps", "distance_km", "estimated_minutes")}
        changed = row.workout_json != json.dumps(stored, ensure_ascii=False)
        row.kind = s["kind"]
        row.title = s["title"]
        row.note = s["title"]
        row.workout_json = json.dumps(stored, ensure_ascii=False)
        if changed:
            row.sent_at = None  # needs to be (re)sent
            row.send_error = None
        rows.append(row)
    db.commit()
    return rows


# ------------------------------------------------------------------ Garmin
def send_session(db: Session, client, run_date: date) -> PlannedRun:
    row = db.query(PlannedRun).filter(PlannedRun.run_date == run_date).first()
    if row is None or not row.workout_json:
        raise ValueError(f"No pasted session on {run_date.isoformat()}")
    session = session_from_dict(json.loads(row.workout_json))
    payload = to_garmin_workout(session, run_date.strftime("%d/%m"))
    try:
        if row.garmin_workout_id:
            try:
                client.update_workout(row.garmin_workout_id, payload)
            except Exception as e:  # deleted in Garmin Connect meanwhile -> create again
                logger.info(f"Update of workout {row.garmin_workout_id} failed ({e}), creating a new one")
                row.garmin_workout_id = None
                row.garmin_schedule_id = None
        if not row.garmin_workout_id:
            resp = client.upload_workout(payload) or {}
            row.garmin_workout_id = int(resp["workoutId"])
        if not row.garmin_schedule_id:
            sched = client.schedule_workout(row.garmin_workout_id, run_date.isoformat()) or {}
            sid = sched.get("workoutScheduleId") or sched.get("id")
            row.garmin_schedule_id = int(sid) if sid else None
        row.sent_at = datetime.utcnow()
        row.send_error = None
    except Exception as e:
        row.send_error = str(e)[:500]
        logger.error(f"Could not send run of {run_date}: {e}")
    db.commit()
    return row


# ------------------------------------------------------------------ delete
def _ignore_missing(fn, *args) -> None:
    """Garmin call that may fail because the user already deleted it in Garmin Connect."""
    try:
        fn(*args)
    except Exception as e:
        if "404" in str(e) or "not found" in str(e).lower():
            return
        raise


def remove_from_garmin(client, workout_id: Optional[int], schedule_id: Optional[int]) -> None:
    """Takes a session off the calendar/watch and deletes the workout this app created."""
    if client is None:
        return
    if schedule_id:
        _ignore_missing(client.unschedule_workout, schedule_id)
    if workout_id:
        _ignore_missing(client.delete_workout, workout_id)


def delete_session(db: Session, client, run_date: date) -> bool:
    """Deletes the day's run (and its Garmin workout). Returns False if there was nothing."""
    row = db.query(PlannedRun).filter(PlannedRun.run_date == run_date).first()
    if row is None:
        return False
    remove_from_garmin(client, row.garmin_workout_id, row.garmin_schedule_id)  # raises -> nothing deleted
    db.delete(row)
    db.commit()
    return True
