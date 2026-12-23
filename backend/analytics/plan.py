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

from ..database.memo import memoized, reads_once, setting
from ..database.models import Activity, AppMeta, Exercise, Injury, StrengthExercise, StrengthWorkout, SyncLog
from ..injuries.protocol import PHASES, active_injuries, adjust_for_injuries, exercise_effect, running_advice
from ..injuries.zones import movement_patterns, zone_impact, zone_label
from ..recommendations.engine import _session_summary, build_set_plan, build_suggestion, recent_window, recent_sessions_many, with_reps
from ..workouts import coach
from ..workouts.arrange import order_session
from ..workouts.combine import MAX_SETS, pick_main
from ..workouts.increments import min_weight, weight_increment
from ..workouts.naming import DEFAULT_ROTATION, GYM_SPLITS, MAX_PARTS, SPLIT_BY_KEY, combo_key, meta_for, parts_of
from .day_status import get_all as get_status
from .run_plan import GYM_WEEKDAYS, LOWER_BODY_SPLITS, apply_running_context, get_runs, load_score, plan_week, planned_sessions_by_day, run_volume_lookup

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
    row = setting(db, ROTATION_KEY)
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


SCHEDULE_KEY = "gym_week_schedule"
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def get_schedule(db: Session) -> Optional[List[Optional[str]]]:
    """
    Fixed week (Settings): 7 slots Monday..Sunday, each a split key or None (rest).
    None when not set (or every day is rest): then the rolling rotation is used.
    """
    row = setting(db, SCHEDULE_KEY)
    try:
        saved = json.loads(row.value) if row and row.value else None
    except ValueError:
        saved = None
    if not isinstance(saved, list) or len(saved) != 7:
        return None
    clean = [k if k in SPLIT_BY_KEY and k in DEFAULT_ROTATION else None for k in saved]
    return clean if any(clean) else None


def set_schedule(db: Session, days: Optional[List[Optional[str]]]) -> Optional[List[Optional[str]]]:
    """Saves the fixed week; None / all rest days switches back to the rolling rotation."""
    if days is not None:
        if len(days) != 7:
            raise ValueError("The week needs 7 days (Monday to Sunday)")
        for k in days:
            if k is not None and k not in DEFAULT_ROTATION:
                raise ValueError(f"Unknown split: {k}")
    value = json.dumps(days) if days and any(days) else ""
    row = db.get(AppMeta, SCHEDULE_KEY)
    if row is None:
        db.add(AppMeta(key=SCHEDULE_KEY, value=value))
    else:
        row.value = value
    return days if days and any(days) else None


OVERRIDES_KEY = "gym_day_overrides"
KEEP_OVERRIDES_DAYS = 45


def get_day_overrides(db: Session) -> Dict[str, List[str]]:
    """
    What the user chose for a specific date, on top of the usual week: {"2026-12-09": ["chest", "back"],
    "2026-12-11": []}. A list of 1-2 gym splits; an empty list = rest that day.
    """
    row = setting(db, OVERRIDES_KEY)
    try:
        saved = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    out: Dict[str, List[str]] = {}
    for iso, parts in (saved.items() if isinstance(saved, dict) else []):
        try:
            date.fromisoformat(iso)
        except ValueError:
            continue
        if isinstance(parts, list):
            key = combo_key(parts)
            out[iso] = parts_of(key)
    return out


def set_day_override(db: Session, day: date, splits: Optional[List[str]]) -> Dict[str, List[str]]:
    """splits: 1-2 gym splits, [] = rest that day, None = back to the usual week."""
    data = get_day_overrides(db)
    if splits is None:
        data.pop(day.isoformat(), None)
    else:
        for k in splits:
            if k not in DEFAULT_ROTATION and not (k == "extra" and len(splits) == 1):
                raise ValueError(f"Unknown split: {k}")
        if len(set(splits)) > MAX_PARTS:
            raise ValueError(f"At most {MAX_PARTS} splits in one day")
        data[day.isoformat()] = parts_of(combo_key(splits))
    cutoff = (date.today() - timedelta(days=KEEP_OVERRIDES_DAYS)).isoformat()
    data = {k: v for k, v in data.items() if k >= cutoff}
    row = db.get(AppMeta, OVERRIDES_KEY)
    if row is None:
        db.add(AppMeta(key=OVERRIDES_KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)
    return data


AUTO_KEY = "gym_auto_plan"


def get_auto(db: Session) -> bool:
    """Auto mode: the app decides each week what goes on which day (runs, fatigue, what is done)."""
    row = setting(db, AUTO_KEY)
    return bool(row and row.value == "1")


def set_auto(db: Session, on: bool) -> bool:
    row = db.get(AppMeta, AUTO_KEY)
    if row is None:
        db.add(AppMeta(key=AUTO_KEY, value="1" if on else "0"))
    else:
        row.value = "1" if on else "0"
    return on


def normalize_split(split: Optional[str]) -> Optional[str]:
    """A valid split key ('chest') or combined day ('chest+back', either order); None if it is neither."""
    parts = parts_of(split)
    if len(parts) == 1 and parts[0] in SPLIT_BY_KEY:
        return parts[0]
    if 2 <= len(parts) and all(p in DEFAULT_ROTATION for p in parts):
        return combo_key(parts)
    return None


@reads_once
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
    schedule = get_schedule(db)
    if schedule:
        # fixed week: the splits in the order they appear Monday -> Sunday
        rotation = list(dict.fromkeys(k for k in schedule if k))
    else:
        rotation = get_rotation(db)
    this_week = [a for a in acts if a.start_time_local.date() >= monday]
    done_this_week: Dict[str, Activity] = {}
    for a in this_week:  # a combined day (chest+back) counts for each of its splits
        for p in parts_of(a.workout_split):
            done_this_week[p] = a
    done_today = [a for a in this_week if a.start_time_local.date() == today]

    last_by_split: Dict[str, Activity] = {}
    for a in acts:
        for p in parts_of(a.workout_split):
            last_by_split[p] = a

    pending = [k for k in rotation if k not in done_this_week]

    # Rolling rotation: anchored on the last rotation split actually trained.
    anchor = next((a for a in reversed(acts) if any(p in rotation for p in parts_of(a.workout_split))), None)
    anchor_split = None
    if anchor:  # a combined day: the rotation goes on after its last split
        anchor_split = max((p for p in parts_of(anchor.workout_split) if p in rotation), key=rotation.index)
    anchor_date = anchor.start_time_local.date() if anchor else None

    overrides = get_day_overrides(db)
    day_status = get_status(db)
    for iso, state in day_status.items():
        if state == "sick" and iso >= today.isoformat():
            overrides[iso] = []  # sick: that day is off, its session moves to another one

    def cycle_for(d: date) -> Optional[str]:
        chosen_for_day = overrides.get(d.isoformat())
        if chosen_for_day is not None:  # picked in the app for this exact date ([] = rest)
            return combo_key(chosen_for_day)
        if schedule:
            return schedule[d.weekday()]  # None = rest day
        return cycle_split(rotation, anchor_split, anchor_date, d)

    week_days = {monday + timedelta(days=i) for i in range(7)}
    extra_days = {date.fromisoformat(k).weekday() for k in overrides if date.fromisoformat(k) in week_days}

    auto = get_auto(db)
    week = plan_week(
        db, today, rotation,
        {k: a.start_time_local.date() for k, a in done_this_week.items()},
        bool(done_today),
        cycle_for=None if auto else cycle_for,
        gym_weekdays=(tuple(sorted(set(GYM_WEEKDAYS) | extra_days)) if auto
                      else tuple(range(7)) if schedule else (tuple(sorted(set(GYM_WEEKDAYS) | extra_days)) if extra_days else None)),
        fixed={date.fromisoformat(k): combo_key(v) for k, v in overrides.items()} if auto else None,
        last_trained={k: a.start_time_local.date() for k, a in last_by_split.items()} if auto else None,
        skip_run_days=auto,
        extra_if_free=auto,
    )
    for d in week["days"]:
        d["override"] = overrides.get(d["date"])  # what was picked for this date (None = the usual week)
        d["default"] = schedule[date.fromisoformat(d["date"]).weekday()] if schedule else None
    runs = get_runs(db, today - timedelta(days=1), today + timedelta(days=2), today)
    if auto:  # the planner's pick for today (after training today: the next day's)
        assigned = week["assigned"]
        suggested = assigned.get(today.isoformat()) or (assigned.get((today + timedelta(days=1)).isoformat()) if done_today else None)
    else:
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
            "is_suggested": k in parts_of(suggested),
        })

    chosen = normalize_split(split) or suggested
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
        "mode": "auto" if auto else "schedule" if schedule else "rotation",
        "schedule": schedule,
        "rest_day": (auto or bool(schedule) or today.isoformat() in overrides) and suggested is None,
        "overrides": {k: v for k, v in overrides.items() if date.fromisoformat(k) in week_days},
        "plan": plan,
        "week": week["days"],
        "unscheduled": week["unscheduled"],
        "run_today": runs.get(today),
        "run_session": None if day_status.get(today.isoformat()) == "sick" else planned_sessions_by_day(db, today, today, today).get(today.isoformat()),
        "day_status": day_status.get(today.isoformat()),
        "data_status": data_status(db),
    }


STALE_AFTER_HOURS = 26  # the sync runs once a day


def data_status(db: Session, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Whether the loads come from fresh Garmin data (no error text: the plan is on a public link)."""
    now = now or datetime.utcnow()
    last = db.query(SyncLog).order_by(SyncLog.id.desc()).first()
    ok = db.query(SyncLog).filter(SyncLog.status == "SUCCESS").order_by(SyncLog.id.desc()).first()
    when = (ok.sync_end or ok.sync_start) if ok else None
    failed = bool(last and last.status == "FAILED")
    old = when is None or now - when > timedelta(hours=STALE_AFTER_HOURS)
    return {"stale": bool(last) and (failed or old), "last_sync_failed": failed,
            "last_ok": when.isoformat() + "Z" if when else None}


IGNORED_GROUPS = {"Abs", "Other", "Cardio", None, ""}
LOOKBACK_GYM_DAYS = 75  # covers the 60-day progression window + the day before each session


def _groups_of(act: Activity) -> set:
    """Muscle groups that got real work (2+ working sets) in a gym session."""
    out: Dict[str, int] = defaultdict(int)
    if act.strength:
        for se in act.strength.exercises:
            g = se.exercise.metadata_info.muscle_group if se.exercise and se.exercise.metadata_info else None
            if g in IGNORED_GROUPS:
                continue
            out[g] += sum(1 for st in se.sets if (st.set_type or "").upper() != "WARMUP" and (st.reps or 0) > 0) or 1
    return {g for g, n in out.items() if n >= 2}


def _split_groups(sessions: List[Activity]) -> set:
    groups: set = set()
    for a in sessions:
        groups |= _groups_of(a)
    return groups


@memoized
def _gym_groups_by_day(db: Session, start: date, end: date) -> Dict[date, set]:
    """day -> muscle groups trained that day (gym sessions in [start, end))."""
    acts = (
        db.query(Activity)
        .options(
            selectinload(Activity.strength).selectinload(StrengthWorkout.exercises).selectinload(StrengthExercise.sets),
            selectinload(Activity.strength).selectinload(StrengthWorkout.exercises)
            .selectinload(StrengthExercise.exercise).selectinload(Exercise.metadata_info),
        )
        .filter(Activity.activity_type == "STRENGTH_TRAINING")
        .filter(Activity.start_time_local >= datetime.combine(start, datetime.min.time()))
        .filter(Activity.start_time_local < datetime.combine(end, datetime.min.time()))
        .all()
    )
    out: Dict[date, set] = defaultdict(set)
    for a in acts:
        out[a.start_time_local.date()] |= _groups_of(a)
    return out


def _overlap(gym_days: Dict[date, set], day: date, split_groups: set) -> List[str]:
    """Muscle groups of this split already trained the day before (e.g. legs yesterday, glutes today)."""
    return sorted(gym_days.get(day - timedelta(days=1), set()) & split_groups)


def _past_fatigue_lookup(db: Session, split: str, today: date, gym_days: Optional[Dict[date, set]] = None,
                         split_groups: Optional[set] = None):
    """
    date (iso) -> fatigue level that day ("fresh" ... "heavy"), with the same rules as today's
    plan: runs around that day, the recovery data of that morning and the weekly running load.
    Lets the progression tell a deliberately lighter "tired day" from a real loss of strength.
    """
    from ..garmin.wellness import wellness_context
    from ..recommendations.engine import LOOKBACK_DAYS
    from ..running.effort import load_history, weekly_load_from_history

    start = today - timedelta(days=LOOKBACK_DAYS + 7)
    state: Dict[str, Any] = {}
    cache: Dict[str, Optional[str]] = {}

    def lookup(day_iso: Optional[str]) -> Optional[str]:
        if not day_iso:
            return None
        if day_iso in cache:
            return cache[day_iso]
        d = date.fromisoformat(day_iso)
        if d < start or d >= today:
            cache[day_iso] = None
            return None
        if "runs" not in state:  # loaded lazily, once
            state["runs"] = get_runs(db, start - timedelta(days=1), today, today)
            state["volume"] = run_volume_lookup(db, start, today) if split in LOWER_BODY_SPLITS else None
            state["hist"] = load_history(db, datetime.combine(today, datetime.min.time())) if split in LOWER_BODY_SPLITS else None
        weekly = weekly_load_from_history(state["hist"], d) if state["hist"] is not None else None
        overlap = _overlap(gym_days, d, split_groups) if gym_days is not None and split_groups else None
        volume = state["volume"](d) if state["volume"] else None
        level = load_score(state["runs"], d, split, wellness_context(db, d), weekly, gym_yesterday=overlap,
                           volume=volume)["level"]
        cache[day_iso] = level
        return level

    return lookup


SIGNAL_NAMES = (
    ("readiness_score", "Training Readiness"),
    ("sleep_score", "sleep"),
    ("sleep_hours", "sleep"),
    ("hrv_last_night", "HRV"),
    ("resting_hr", "resting HR"),
    ("body_battery_wake", "Body Battery"),
    ("stress_avg", "stress"),
    ("recovery_hours", "recovery time"),
    ("acwr_feedback", "training load (all activities)"),
)


def _signals_used(wellness: Optional[Dict[str, Any]], runs: Dict[date, Dict[str, Any]], split: str) -> Dict[str, Any]:
    """Which watch data went into today's loads (names only: the plan is on a public link)."""
    used: List[str] = []
    for key, name in SIGNAL_NAMES:
        if wellness and wellness.get(key) is not None and name not in used:
            used.append(name)
    if split in LOWER_BODY_SPLITS:
        used.append("runs (done + planned)")
    used += ["yesterday's gym session", "full history of each exercise"]
    return {
        "watch_data": used,
        "watch_day": wellness.get("day") if wellness else None,
        "missing_watch_data": not wellness,
    }


VERY_HEAVY_SCORE = 6   # very poor recovery + hard runs + more: better to rest
KEEP_MAIN = 3          # exercises always kept (the first ones of the routine = the main lifts)


def trim_for_fatigue(exercises: List[Dict[str, Any]], load: Dict[str, Any]) -> bool:
    """
    Only when everything is heavy: very tired (level 'heavy') -> the last 1-2 accessory exercises go;
    extreme fatigue -> rest is suggested and, if he trains anyway, only the first 3 stay.
    Normal / somewhat tired days keep every exercise (weights are adjusted instead).
    Returns True when resting is the suggestion.
    """
    if load.get("level") != "heavy":
        return False
    score = load.get("score", 0)
    active = [e for e in exercises if not e.get("skipped_last_time") and e["suggestion"]["action"] != "SKIP"]
    if score >= VERY_HEAVY_SCORE:
        drop = active[KEEP_MAIN:]
        why = "Very high fatigue today: resting is the best option. If you train, only the first exercises, light."
    else:
        n_drop = 2 if len(active) >= 6 else 1 if len(active) >= KEEP_MAIN + 1 else 0
        drop = active[len(active) - n_drop:] if n_drop else []
        why = "Very tired today: shorter session, this accessory exercise goes (the main lifts stay)."
    for e in drop:
        sug = dict(e["suggestion"])
        sug["reasons"] = [why] + list(sug.get("reasons") or [])
        sug.update({"action": "SKIP", "headline": "Skip today", "suggested_weight": 0.0, "set_plan": [],
                    "fatigue_skip": True})
        e["suggestion"] = sug
    return score >= VERY_HEAVY_SCORE


def _build_split_plan(db: Session, split: str, today: date, monday: date, runs: Dict[date, Dict[str, Any]]) -> Dict[str, Any]:
    parts = parts_of(split)
    if split == "extra":
        plan = _build_single_plan(db, split, today, monday, runs, picked=coach.refuerzo(db, today))
        _mark_added(plan["exercises"], "")
        plan["exercises"] = order_session(plan["exercises"])
        return plan
    plan = (_combined_plan(db, split, parts, today, monday, runs) if len(parts) > 1
            else _build_single_plan(db, split, today, monday, runs))
    _coach(db, plan, split, today, monday, runs)
    plan["exercises"] = order_session(plan["exercises"])  # arms at the end, as a superset when possible
    return plan


def _mark_added(exercises: List[Dict[str, Any]], tag: str) -> None:
    """Exercises that are not in his Garmin routine: they are added to the watch workout."""
    for e in exercises:
        e["added"] = True
        sug = e["suggestion"]
        if (sug.get("suggested_sets") or 0) > MAX_SETS:  # something added is never more than 3 sets
            sug["suggested_sets"] = MAX_SETS
            sug["set_plan"] = build_set_plan(sug, e["last"])
        if tag:
            e["name"] = f"{e['name']} ({tag})"


def _coach(db: Session, plan: Dict[str, Any], split: str, today: date, monday: date, runs: Dict[date, Dict[str, Any]]) -> None:
    """On top of the routine: the 4-week accessory change, and arms/shoulders left out this week."""
    if not plan["exercises"]:
        return
    if not any(p not in LOWER_BODY_SPLITS for p in parts_of(split)):
        return  # legs and glutes stay legs and glutes: arms wait for the next upper-body day
    swaps = coach.rotation(db, today, [e["exercise_key"] for e in plan["exercises"]])
    if swaps:
        new = _build_single_plan(db, split if split in SPLIT_BY_KEY else parts_of(split)[0], today, monday, runs,
                                 picked=list(swaps.values()))["exercises"]
        _mark_added(new, "rotation")
        for old, ex in zip(swaps, new):
            i = next(i for i, e in enumerate(plan["exercises"]) if e["exercise_key"] == old)
            ex["part"] = plan["exercises"][i].get("part", ex["part"])
            plan["exercises"][i] = ex
            plan.setdefault("left_out", []).append(old)
    extra = coach.missed(db, today, [e["exercise_key"] for e in plan["exercises"]])
    if extra:
        new = _build_single_plan(db, "extra", today, monday, runs, picked=extra)["exercises"]
        _mark_added(new, "extra")
        for e in new:
            e["part"] = parts_of(split)[0]
        plan["exercises"] = plan["exercises"] + new


def _combined_plan(db: Session, split: str, parts: List[str], today: date, monday: date,
                   runs: Dict[date, Dict[str, Any]]) -> Dict[str, Any]:
    """Two splits in one session: each one's own plan (exercises, loads, fatigue), one after the other."""
    plans = [_build_single_plan(db, p, today, monday, runs) for p in parts]
    meta = meta_for(split)
    loads = [p["load_context"] for p in plans]
    load = dict(max(loads, key=lambda l: l["score"]))  # the session is as tired as its most tired part
    notes: List[str] = []
    for l in loads:
        notes += [n for n in l.get("notes") or [] if n not in notes]
    load["notes"] = notes
    # one session, not two routines in a row: the main movements of each, fewer sets
    exercises: List[Dict[str, Any]] = []
    left_out: List[str] = []
    for part, p in zip(parts, plans):
        picked = pick_main(p["exercises"], part)
        for e in picked:
            sug = e["suggestion"]
            if (sug.get("suggested_sets") or 0) > MAX_SETS:
                sug["suggested_sets"] = MAX_SETS
                sug["set_plan"] = build_set_plan(sug, e["last"])
        exercises += picked
    kept = {e["exercise_key"] for e in exercises}
    for p in plans:
        left_out += [e["exercise_key"] for e in p["exercises"] if e["exercise_key"] not in kept and e["exercise_key"] not in left_out]
    return {
        "split": split,
        "label": meta["label"],
        "emoji": meta["emoji"],
        "parts": [{"split": p["split"], "label": p["label"], "emoji": p["emoji"], "exercises": len(p["exercises"])} for p in plans],
        "reference_session": next((p["reference_session"] for p in plans if p.get("reference_session")), None),
        "load_context": load,
        "rest_suggested": any(p.get("rest_suggested") for p in plans),
        "exercises": exercises,
        "left_out": left_out,
    }


def _build_single_plan(db: Session, split: str, today: date, monday: date, runs: Dict[date, Dict[str, Any]],
                       picked: Optional[List[StrengthExercise]] = None) -> Dict[str, Any]:
    meta = SPLIT_BY_KEY[split]
    from ..workouts.assist import get_assist

    assisted = get_assist(db)
    start_of_today = datetime.combine(today, datetime.min.time())
    from ..garmin.wellness import wellness_context
    from ..running.effort import weekly_running_load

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

    split_groups = _split_groups(sessions)
    gym_days = _gym_groups_by_day(db, today - timedelta(days=LOOKBACK_GYM_DAYS), today)
    wellness = wellness_context(db, today)
    weekly = weekly_running_load(db, today) if split in LOWER_BODY_SPLITS else None
    volume = run_volume_lookup(db, today, today)(today) if split in LOWER_BODY_SPLITS else None
    load = load_score(runs, today, split, wellness, weekly, volume=volume,
                      gym_yesterday=_overlap(gym_days, today, split_groups))  # only short notes reach the (public) API
    load["signals"] = _signals_used(wellness, runs, split)
    injuries = active_injuries(db, today)
    load["injuries"] = [
        {"id": i.id, "label": zone_label(i.zone, i.side), "phase": i.phase, "phase_label": PHASES[i.phase]["label"],
         "running": running_advice(i), "checkin_due": bool(i.next_checkin and i.next_checkin <= today)}
        for i in injuries
    ]

    if picked is not None:
        sessions = []
    if not sessions and not picked:
        return {
            "split": split,
            "label": meta["label"],
            "emoji": meta["emoji"],
            "reference_session": None,
            "load_context": load,
            "exercises": [],
        }

    ref = sessions[0] if sessions else None
    ref_date = ref.start_time_local.date() if ref else None
    ordered: List[StrengthExercise] = (list(picked) if picked is not None
                                       else sorted(ref.strength.exercises, key=lambda e: e.order_in_workout) if ref.strength else [])
    seen = {se.exercise_id for se in ordered}
    skipped: List[StrengthExercise] = []
    for older in sessions[1:]:
        if not older.strength:
            continue
        for se in sorted(older.strength.exercises, key=lambda e: e.order_in_workout):
            if se.exercise_id not in seen:
                seen.add(se.exercise_id)
                skipped.append(se)

    past_fatigue = _past_fatigue_lookup(db, split, today, gym_days, split_groups)
    all_injuries = db.query(Injury).all()

    def _hurt_then(ex: Exercise, day_iso: Optional[str]) -> bool:
        """That session was done while an injury limited this exercise: lighter on purpose."""
        if not day_iso or not all_injuries:
            return False
        d = date.fromisoformat(day_iso)
        group = ex.metadata_info.muscle_group if ex.metadata_info else None
        patterns = movement_patterns(ex.name, group, ex.display_name)
        return any(i.started_on <= d <= (i.resolved_on or today) and zone_impact(i.zone, patterns) > 0 for i in all_injuries)

    from ..workouts.routine_rules import excluded_for

    excluded = set(excluded_for(db, split))  # exercises the user dropped from this day for good
    exercises_out = []
    history = recent_sessions_many(db, [se.exercise_id for se in ordered + skipped], before=start_of_today)
    for se, was_skipped in [(e, False) for e in ordered] + [(e, True) for e in skipped]:
        ex = se.exercise
        name_l = (ex.display_name or "").lower()
        if "unknown" in name_l or (ex.name or "").upper() in excluded:
            continue
        long_rows = history[ex.id]
        rows = recent_window(long_rows, start_of_today)
        if not rows:
            continue
        if ex.name.upper() in assisted:  # the stored weight is the assistance: progress by reps
            from ..workouts.assist import as_bodyweight

            summaries = with_reps([as_bodyweight(_session_summary(s, when)) for s, when in rows])
        else:
            summaries = with_reps([_session_summary(s, when) for s, when in rows])
        for summ in summaries:
            summ["fatigue"] = "injury" if _hurt_then(ex, summ["date"]) else past_fatigue(summ["date"])
        last = summaries[0]
        long_hist = [_session_summary(s, when) for s, when in long_rows]
        if ex.name.upper() in assisted:
            long_hist = [as_bodyweight(h) for h in long_hist]
        suggestion = build_suggestion(summaries, weight_increment(ex.name), today=today, long_history=long_hist,
                                      min_w=min_weight(ex.name))
        suggestion = apply_running_context(suggestion, load, last["weight"], last["reps_at_top"], ex.name)
        group = ex.metadata_info.muscle_group if ex.metadata_info else None
        suggestion = adjust_for_injuries(suggestion, exercise_effect(injuries, ex.name, group, ex.display_name), ex.name)
        suggestion["set_plan"] = build_set_plan(suggestion, last)
        prev = summaries[1] if len(summaries) > 1 else None
        delta = round(last["weight"] - prev["weight"], 1) if prev else None
        exercises_out.append({
            "exercise_id": ex.id,
            "exercise_key": ex.name,
            "category": ex.default_category,
            "name": ex.display_name,
            "muscle_group": ex.metadata_info.muscle_group if ex.metadata_info else "Other",
            "image_url": _image_for(db, ex),
            "skipped_last_time": was_skipped,
            "assist_lb": assisted.get(ex.name.upper()),
            "part": split,
            "last": last,
            "previous": prev,
            "weight_change_vs_previous": delta,
            "suggestion": suggestion,
            "weight_alert": getattr(long_rows[0][0], "ignored_slips", None),  # sessions left out: impossible weight
        })

    rest_suggested = trim_for_fatigue(exercises_out, load)
    done_this_week = bool(ref_date and ref_date >= monday)
    return {
        "split": split,
        "label": meta["label"],
        "emoji": meta["emoji"],
        "reference_session": None if ref is None else {
            "activity_id": ref.id,
            "date": ref_date.isoformat(),
            "name": ref.activity_name,
            "days_ago": (today - ref_date).days,
            "is_this_week": done_this_week,
            "total_volume_lb": ref.strength.total_volume_kg if ref.strength else 0,
            "total_sets": ref.strength.total_sets_count if ref.strength else 0,
        },
        "load_context": load,
        "rest_suggested": rest_suggested,
        "exercises": exercises_out,
    }
