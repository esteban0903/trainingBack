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

from ..database.memo import setting
from ..database.models import AppMeta, PlannedRun
from .workout_text import parse_week, session_from_dict, session_to_dict, to_garmin_workout

logger = logging.getLogger("running.sessions")

AUTO_SEND_KEY = "auto_send_running"


# ------------------------------------------------------------------ settings
def get_auto_send(db: Session) -> bool:
    row = setting(db, AUTO_SEND_KEY)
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
    target_note = None
    from .targets import apply_to_session, get_enabled, run_targets
    if get_enabled(db):
        try:
            t = run_targets(db, run_date)
            if t and t.get("mode") != "none":
                apply_to_session(session, t)
                target_note = t.get("summary")
        except Exception as e:  # targets are a help, never a reason not to send
            logger.info(f"No run targets for {run_date}: {e}")
    payload = to_garmin_workout(session, run_date.strftime("%d/%m"))
    if target_note:
        payload["description"] = f"Auto targets: {target_note}"[:500]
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


# ------------------------------------------------------------------ edit / move
def session_edit_text(db: Session, run_date: date) -> str:
    from .workout_text import session_text

    row = db.query(PlannedRun).filter(PlannedRun.run_date == run_date).first()
    if row is None or not row.workout_json:
        raise ValueError(f"No pasted session on {run_date.isoformat()}")
    return session_text(json.loads(row.workout_json))


def update_session(db: Session, client, run_date: date, text: str, today: Optional[date] = None,
                   send: Optional[bool] = None) -> PlannedRun:
    """
    Replaces the session of `run_date` with the edited text (its date line can move it to another
    day). If it was on the watch (or auto-send is on) the Garmin workout is updated and rescheduled.
    """
    row = db.query(PlannedRun).filter(PlannedRun.run_date == run_date).first()
    if row is None:
        raise ValueError(f"No run planned on {run_date.isoformat()}")
    result = preview(text, today)
    sessions = result["sessions"]
    if len(sessions) != 1:
        raise ValueError("Write exactly one session (its date line and its steps)")
    s = sessions[0]
    if not s["ok"]:
        raise ValueError("; ".join(e["message"] for e in s["errors"]) or "The session has errors")
    new_date = date.fromisoformat(s["date"])
    if new_date != run_date and db.query(PlannedRun).filter(PlannedRun.run_date == new_date).first():
        raise ValueError(f"There is already a run on {new_date.isoformat()}: delete or move that one first")
    was_on_watch = bool(row.garmin_workout_id and row.sent_at)
    if new_date != run_date and row.garmin_schedule_id and client is not None:
        _ignore_missing(client.unschedule_workout, row.garmin_schedule_id)  # off the old day
        row.garmin_schedule_id = None
    stored = {k: s[k] for k in ("date", "title", "kind", "steps", "distance_km", "estimated_minutes")}
    row.run_date = new_date
    row.kind, row.title, row.note = s["kind"], s["title"], s["title"]
    row.workout_json = json.dumps(stored, ensure_ascii=False)
    row.sent_at, row.send_error = None, None
    db.commit()
    should_send = send if send is not None else (was_on_watch or get_auto_send(db))
    if should_send and client is not None:
        row = send_session(db, client, new_date)
    return row


def move_session(db: Session, client, run_date: date, to: date, today: Optional[date] = None) -> PlannedRun:
    """Moves the run to another day (and on the watch calendar if it was there)."""
    from .workout_text import session_text

    row = db.query(PlannedRun).filter(PlannedRun.run_date == run_date).first()
    if row is None:
        raise ValueError(f"No run planned on {run_date.isoformat()}")
    if not row.workout_json:  # a planned day without a pasted session: just the date
        if db.query(PlannedRun).filter(PlannedRun.run_date == to).first():
            raise ValueError(f"There is already a run on {to.isoformat()}")
        row.run_date = to
        db.commit()
        return row
    d = json.loads(row.workout_json)
    d["date"] = to.isoformat()
    return update_session(db, client, run_date, session_text(d), today)
