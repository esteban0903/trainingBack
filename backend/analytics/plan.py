"""
Today's Training Plan
=====================
Answers "what should I train today and with how much?":

* Suggests the gym split with a rolling rotation anchored on the last split
  actually trained: every weekday moves one step forward, so if Monday's chest
  was skipped, Tuesday suggests legs. Training any split (the user can always
  pick one) restarts the rotation from it: chest on Tuesday -> legs on Wednesday.
  Leg/glute days are still flagged against hard runs (see run_plan.py).
* For the chosen split, lists the exercises of the last session(s) of that
  split with what was lifted last time (working sets only, no warm-ups) and a
  double-progression suggestion (last ~2 months of history), adjusted for the
  runs done/planned around that day.
"""

import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session, selectinload

from ..database.models import Activity, AppMeta, Exercise, StrengthExercise, StrengthWorkout
from ..recommendations.engine import _session_summary, build_suggestion, history_sessions, with_reps
from ..workouts.increments import weight_increment
from ..workouts.naming import DEFAULT_ROTATION, GYM_SPLITS, SPLIT_BY_KEY
from .run_plan import LOWER_BODY_SPLITS, apply_running_context, get_runs, load_score, plan_week

LOOKBACK_WEEKS = 10


def _week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _rotation_order(acts: List[Activity]) -> List[str]:
    """Usual order of the splits, from the median weekday each one is trained."""
    days: Dict[str, List[int]] = defaultdict(list)
    for a in acts:
        if a.workout_split in DEFAULT_ROTATION:
            days[a.workout_split].append(a.start_time_local.weekday())
    default_pos = {k: i for i, k in enumerate(DEFAULT_ROTATION)}
    return sorted(
        DEFAULT_ROTATION,
        key=lambda k: (median(days[k]) if days.get(k) else 10 + default_pos[k], default_pos[k]),
    )


def _weekday_steps(anchor: date, day: date) -> int:
    """How many rotation steps `day` is after `anchor`: one per weekday (Mon-Fri), at least one.
    Weekends point to the same step as the following Monday."""
    n = 0
    d = anchor
    while d < day:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    if day.weekday() >= 5:
        n += 1
    return max(n, 1)


def cycle_split(rotation: List[str], anchor_split: Optional[str], anchor_date: Optional[date], day: date) -> Optional[str]:
    """Split the rolling rotation suggests for `day`, counting from the last split trained."""
    if not rotation:
        return None
    if anchor_split not in rotation or anchor_date is None:
        return rotation[0]
    return rotation[(rotation.index(anchor_split) + _weekday_steps(anchor_date, day)) % len(rotation)]


def _image_for(db: Session, ex: Exercise) -> Optional[str]:
    from ..api.router import exercise_image  # local import to avoid a cycle

    return exercise_image(db, ex)


ROTATION_KEY = "gym_rotation"


def get_rotation(db: Session) -> List[str]:
    """The user's split order (Settings); the default order when nothing valid is saved."""
    row = db.get(AppMeta, ROTATION_KEY)
    try:
        saved = json.loads(row.value) if row and row.value else []
    except ValueError:
        saved = []
    out: List[str] = []
    for k in saved:
        if k in DEFAULT_ROTATION and k not in out:
            out.append(k)
    return out or list(DEFAULT_ROTATION)


def set_rotation(db: Session, keys: List[str]) -> List[str]:
    clean: List[str] = []
    for k in keys:
        if k not in DEFAULT_ROTATION:
            raise ValueError(f"Unknown split: {k}")
        if k not in clean:
            clean.append(k)
    if not clean:
        raise ValueError("The rotation needs at least one split")
    row = db.get(AppMeta, ROTATION_KEY)
    if row is None:
        db.add(AppMeta(key=ROTATION_KEY, value=json.dumps(clean)))
    else:
        row.value = json.dumps(clean)
    return clean


def get_today_plan(db: Session, today: Optional[date] = None, split: Optional[str] = None) -> Dict[str, Any]:
    today = today or date.today()
    monday = _week_monday(today)
    since = datetime.combine(monday - timedelta(weeks=LOOKBACK_WEEKS), datetime.min.time())
    end_today = datetime.combine(today, datetime.max.time())

    acts = (
        db.query(Activity)
        .filter(Activity.activity_type == "STRENGTH_TRAINING")
        .filter(Activity.start_time_local >= since)
        .filter(Activity.start_time_local <= end_today)
        .order_by(Activity.start_time_local.asc())
        .all()
    )

    # Fixed order (chest -> legs -> back -> glutes -> shoulders): a predictable "what's next" even when days are
    # skipped or swapped. (_rotation_order, the median-weekday order, is no longer used for the suggestion.)
    rotation = get_rotation(db)
    this_week = [a for a in acts if a.start_time_local.date() >= monday]
    done_this_week: Dict[str, Activity] = {}
    for a in this_week:
        if a.workout_split:
            done_this_week[a.workout_split] = a
    done_today = [a for a in this_week if a.start_time_local.date() == today]

    last_by_split: Dict[str, Activity] = {}
    for a in acts:
        if a.workout_split:
            last_by_split[a.workout_split] = a

    pending = [k for k in rotation if k not in done_this_week]

    # Rolling rotation: anchored on the last rotation split actually trained.
    anchor = next((a for a in reversed(acts) if a.workout_split in rotation), None)
    anchor_split = anchor.workout_split if anchor else None
    anchor_date = anchor.start_time_local.date() if anchor else None

    def cycle_for(d: date) -> Optional[str]:
        return cycle_split(rotation, anchor_split, anchor_date, d)

    week = plan_week(
        db, today, rotation,
        {k: a.start_time_local.date() for k, a in done_this_week.items()},
        bool(done_today),
        cycle_for=cycle_for,
    )
    runs = get_runs(db, today - timedelta(days=1), today + timedelta(days=2), today)
    suggested = cycle_for(today)  # already trained today -> the next one in the rotation

    splits_out = []
    for k in rotation:
        meta = SPLIT_BY_KEY[k]
        done_act = done_this_week.get(k)
        last_act = last_by_split.get(k)
        splits_out.append({
            "key": k,
            "label": meta["label"],
            "short": meta["short"],
            "emoji": meta["emoji"],
            "done_this_week": done_act is not None,
            "done_on": done_act.start_time_local.date().isoformat() if done_act else None,
            "done_activity_id": done_act.id if done_act else None,
            "last_session_date": last_act.start_time_local.date().isoformat() if last_act else None,
            "is_suggested": k == suggested,
        })

    chosen = split if split in SPLIT_BY_KEY else suggested
    plan = _build_split_plan(db, chosen, today, monday, runs) if chosen else None

    days_left = 6 - today.weekday()  # including today: days_left + 1
    return {
        "today": today.isoformat(),
        "week_start": monday.isoformat(),
        "week_end": (monday + timedelta(days=6)).isoformat(),
        "rotation": rotation,
        "splits": splits_out,
        "done_count": len([k for k in rotation if k in done_this_week]),
        "total_splits": len(rotation),
        "pending": pending,
        "suggested_split": suggested,
        "days_left_in_week": days_left + 1,
        "trained_today": [
            {"id": a.id, "name": a.activity_name, "split": a.workout_split} for a in done_today
        ],
        "selected_split": chosen,
        "plan": plan,
        "week": week["days"],
        "unscheduled": week["unscheduled"],
        "run_today": runs.get(today),
    }


def _build_split_plan(db: Session, split: str, today: date, monday: date, runs: Dict[date, Dict[str, Any]]) -> Dict[str, Any]:
    meta = SPLIT_BY_KEY[split]
    start_of_today = datetime.combine(today, datetime.min.time())
    from ..garmin.wellness import wellness_context
    from ..running.effort import weekly_running_load

    wellness = wellness_context(db, today)
    weekly = weekly_running_load(db, today) if split in LOWER_BODY_SPLITS else None
    load = load_score(runs, today, split, wellness, weekly)  # only short notes reach the (public) API

    # Last 3 sessions of this split before today (most recent first)
    sessions = (
        db.query(Activity)
        .options(
            selectinload(Activity.strength)
            .selectinload(StrengthWorkout.exercises)
            .selectinload(StrengthExercise.exercise)
            .selectinload(Exercise.metadata_info),
            selectinload(Activity.strength)
            .selectinload(StrengthWorkout.exercises)
            .selectinload(StrengthExercise.sets),
        )
        .filter(Activity.activity_type == "STRENGTH_TRAINING")
        .filter(Activity.workout_split == split)
        .filter(Activity.start_time_local < start_of_today)
        .order_by(Activity.start_time_local.desc())
        .limit(3)
        .all()
    )

    if not sessions:
        return {
            "split": split,
            "label": meta["label"],
            "emoji": meta["emoji"],
            "reference_session": None,
            "load_context": load,
            "exercises": [],
        }

    ref = sessions[0]
    ref_date = ref.start_time_local.date()
    ordered: List[StrengthExercise] = sorted(ref.strength.exercises, key=lambda e: e.order_in_workout) if ref.strength else []
    seen = {se.exercise_id for se in ordered}
    skipped: List[StrengthExercise] = []
    for older in sessions[1:]:
        if not older.strength:
            continue
        for se in sorted(older.strength.exercises, key=lambda e: e.order_in_workout):
            if se.exercise_id not in seen:
                seen.add(se.exercise_id)
                skipped.append(se)

    exercises_out = []
    for se, was_skipped in [(e, False) for e in ordered] + [(e, True) for e in skipped]:
        ex = se.exercise
        name_l = (ex.display_name or "").lower()
        if "unknown" in name_l:
            continue
        rows = history_sessions(db, ex.id, before=start_of_today)
        if not rows:
            continue
        summaries = with_reps([_session_summary(s, when) for s, when in rows])
        last = summaries[0]
        suggestion = build_suggestion(summaries, weight_increment(ex.name))
        suggestion = apply_running_context(suggestion, load, last["weight"], last["reps_at_top"])
        prev = summaries[1] if len(summaries) > 1 else None
        delta = round(last["weight"] - prev["weight"], 1) if prev else None
        exercises_out.append({
            "exercise_id": ex.id,
            "exercise_key": ex.name,
            "name": ex.display_name,
            "muscle_group": ex.metadata_info.muscle_group if ex.metadata_info else "Other",
            "image_url": _image_for(db, ex),
            "skipped_last_time": was_skipped,
            "last": last,
            "previous": prev,
            "weight_change_vs_previous": delta,
            "suggestion": suggestion,
        })

    done_this_week = ref_date >= monday
    return {
        "split": split,
        "label": meta["label"],
        "emoji": meta["emoji"],
        "reference_session": {
            "activity_id": ref.id,
            "date": ref_date.isoformat(),
            "name": ref.activity_name,
            "days_ago": (today - ref_date).days,
            "is_this_week": done_this_week,
            "total_volume_lb": ref.strength.total_volume_kg if ref.strength else 0,
            "total_sets": ref.strength.total_sets_count if ref.strength else 0,
        },
        "load_context": load,
        "exercises": exercises_out,
    }
