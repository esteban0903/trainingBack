"""
Running Days vs Gym Loads
=========================
The user plans their running days ahead (start of the week or month). Those
days, plus the runs already done (from Garmin), decide:

* how fresh the legs are for a given gym day -> loads go up as usual, are held,
  or drop one step (lower-body days only: legs, glutes);
* on which day of the week each pending gym split fits best, keeping leg and
  glute days away from hard runs.

Past days use the runs actually recorded; today and future days use the plan.
"""

import json
from datetime import date, datetime, timedelta
from itertools import combinations, permutations
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session, selectinload

from ..database.memo import memoized
from ..database.models import Activity, PlannedRun
from ..workouts.increments import step_drop
from ..workouts.naming import DEFAULT_ROTATION, SPLIT_BY_KEY, combo_key, meta_for, parts_of

RUN_KINDS: Dict[str, Dict[str, Any]] = {
    "easy": {"label": "Easy run", "emoji": "🟢", "hard": False},
    "intervals": {"label": "Intervals", "emoji": "🔴", "hard": True},
    "tempo": {"label": "Tempo", "emoji": "🟠", "hard": True},
    "long": {"label": "Long run", "emoji": "🔵", "hard": True},
    "race": {"label": "Race", "emoji": "🏁", "hard": True},
}

LOWER_BODY_SPLITS = {"legs", "glutes"}
GYM_WEEKDAYS = (0, 1, 2, 3, 4)  # Mon-Fri, like the history shows

LEVELS = {
    0: ("fresh", "Fresh"),
    1: ("caution", "Some fatigue"),
    2: ("fatigued", "Tired: hold the loads"),
    4: ("heavy", "Very tired: one lighter day"),
}


def _done_run_kind(act: Activity) -> str:
    name = (act.activity_name or "").lower()
    km = (act.running.distance_meters / 1000.0) if act.running else 0.0
    if "interval" in name or "fartlek" in name:
        return "intervals"
    if "tempo" in name:
        return "tempo"
    if "race" in name and "pre-race" not in name:
        return "race"
    if "long" in name or km >= 14:
        return "long"
    return "easy"


LONG_WORDS = ("larga", "largo", "long", "fondo")
VOLUME_BUILD_RATIO = 1.25  # this week's km vs last week's: a bigger jump tires the legs
SINGLE_LEG_WORDS = ("LUNGE", "STEP_UP", "STEP_CLIMB", "SPLIT_SQUAT")
SINGLE_LEG_TIRED_SETS = 2


def _run_entry(kind: str, source: str, note: Optional[str] = None, km: Optional[float] = None, activity_id: Optional[int] = None) -> Dict[str, Any]:
    meta = RUN_KINDS.get(kind, RUN_KINDS["easy"])
    return {
        "kind": kind,
        "label": meta["label"],
        "emoji": meta["emoji"],
        "hard": meta["hard"],
        "source": source,  # "done" (recorded in Garmin) or "planned"
        "note": note,
        "distance_km": round(km, 1) if km else None,
        "activity_id": activity_id,
        # the long run of the week, even when its distance doesn't make it a "long" run yet
        "week_long": kind == "long" or any(w in (note or "").lower() for w in LONG_WORDS),
    }


@memoized
def get_runs(db: Session, start: date, end: date, today: Optional[date] = None) -> Dict[date, Dict[str, Any]]:
    """Runs per day in [start, end]: recorded runs win; planned runs count for today and the future."""
    today = today or date.today()
    out: Dict[date, Dict[str, Any]] = {}
    for p in db.query(PlannedRun).filter(PlannedRun.run_date >= start, PlannedRun.run_date <= end).all():
        if p.run_date >= today:
            out[p.run_date] = _run_entry(p.kind, "planned", p.note or p.title)
    acts = (
        db.query(Activity)
        .filter(Activity.activity_type == "RUNNING")
        .filter(Activity.start_time_local >= datetime.combine(start, datetime.min.time()))
        .filter(Activity.start_time_local <= datetime.combine(end, datetime.max.time()))
        .all()
    )
    from ..running.effort import analyze_many

    analysis = analyze_many(db, acts) if acts else {}
    rank = {"easy": 0, "moderate": 1, "hard": 2}
    for a in acts:
        d = a.start_time_local.date()
        km = (a.running.distance_meters / 1000.0) if a.running else None
        res = analysis.get(a.id) or {}
        kind = res.get("type") or _done_run_kind(a)
        entry = _run_entry(kind, "done", a.activity_name, km, a.id)
        if res:
            # what the run really was FOR THIS RUNNER (history + Garmin metrics), not just its name
            entry["effort"] = res["effort"]
            entry["effort_label"] = res["effort_label"]
            entry["hard"] = res["effort"] == "hard"
            entry["performance"] = (res.get("performance") or {}).get("level")
        prev = out.get(d)
        # Two runs the same day: keep the hardest one.
        if prev is None or prev["source"] == "planned" or rank.get(entry.get("effort"), 1) > rank.get(prev.get("effort"), 1):
            out[d] = entry
    return out


def _run_weight(entry: Dict[str, Any]) -> int:
    """Fatigue points of a run: done runs by their real effort, planned ones by type."""
    if entry.get("source") == "done" and entry.get("effort"):
        return {"easy": 0, "moderate": 1, "hard": 2}[entry["effort"]]
    return 2 if entry.get("hard") else 1


def _recovery_flags(w: Dict[str, Any]) -> List[str]:
    """Signs of poor recovery vs his own 30-day baseline. Notes stay qualitative: the plan is on the public link."""
    b = w.get("baseline") or {}
    flags: List[str] = []
    bb = w.get("body_battery_wake")
    if bb is not None and (bb < 40 or (b.get("body_battery_wake") and bb <= b["body_battery_wake"] - 20)):
        flags.append("low Body Battery on waking")
    hrv, hrv_base = w.get("hrv_last_night"), b.get("hrv_last_night") or w.get("hrv_weekly_avg")
    if str(w.get("hrv_status") or "").upper() in ("LOW", "POOR"):
        flags.append("low HRV status")
    elif hrv and hrv_base and hrv <= hrv_base * 0.88:
        flags.append("HRV below your usual")
    rhr = w.get("resting_hr")
    rhr_base = b.get("resting_hr") or w.get("resting_hr_7d")
    if rhr and rhr_base and rhr >= rhr_base + 5:
        flags.append("resting HR above your usual")
    st = w.get("stress_avg")
    if st is not None and (st >= 50 or (b.get("stress_avg") and st >= b["stress_avg"] + 12)):
        flags.append("high stress")
    sleep_score, sleep_h = w.get("sleep_score"), w.get("sleep_hours")
    sleep_base = (b.get("sleep_seconds") or 0) / 3600.0
    if (sleep_score is not None and sleep_score < 50) or (sleep_h is not None and sleep_h < 6):
        flags.append("poor sleep")
    elif sleep_h is not None and sleep_base and sleep_h <= sleep_base - 1.5:
        flags.append("slept less than usual")
    if str(w.get("acwr_feedback") or "").upper() in ("POOR", "VERY_POOR"):
        flags.append("training load well above your usual (Garmin)")
    return flags


def _trend_flags(w: Dict[str, Any]) -> List[str]:
    """Several days in a row below his usual (the last 4 days): accumulated fatigue, not one bad night."""
    recent = w.get("recent") or []
    b = w.get("baseline") or {}
    if len(recent) < 3:
        return []
    flags: List[str] = []
    sleeps = [r["sleep_hours"] for r in recent[:3] if r.get("sleep_hours")]
    base_sleep = (b.get("sleep_seconds") or 0) / 3600.0
    if len(sleeps) >= 2 and (sum(1 for h in sleeps if h < 6) >= 2
                             or (base_sleep and sum(sleeps) / len(sleeps) <= base_sleep - 1.0)):
        flags.append("short sleep several nights in a row")
    hrv_base = b.get("hrv_last_night") or w.get("hrv_weekly_avg")
    hrvs = [r["hrv_last_night"] for r in recent if r.get("hrv_last_night")]
    if hrv_base and len(hrvs) >= 3 and sum(1 for h in hrvs if h <= hrv_base * 0.9) >= 3:
        flags.append("HRV below your usual for several days")
    rhr_base = b.get("resting_hr")
    rhrs = [r["resting_hr"] for r in recent[:3] if r.get("resting_hr")]
    if rhr_base and len(rhrs) >= 2 and sum(rhrs) / len(rhrs) >= rhr_base + 4:
        flags.append("resting HR up for several days")
    bbs = [r["body_battery_wake"] for r in recent[:3] if r.get("body_battery_wake") is not None]
    if len(bbs) >= 2 and sum(bbs) / len(bbs) < 40:
        flags.append("low Body Battery for several days")
    return flags


def _wellness_points(w: Optional[Dict[str, Any]]) -> Tuple[int, List[str]]:
    """
    Garmin recovery picture -> fatigue points for leg days (can be -1 when very well recovered).
    Training Readiness already blends sleep, HRV and recovery time, so when it is there the other
    signals only add a point if several agree (no double counting); without it they count more.
    """
    if not w:
        return 0, []
    felt = w.get("felt")
    if felt:  # what he says about his own body weighs more than any "well recovered"
        pts, notes = _watch_points(w)
        return max(pts, 0) + felt["points"], [felt["note"]] + [n for n in notes if not n.startswith("well recovered")]
    return _watch_points(w)


def _watch_points(w: Dict[str, Any]) -> Tuple[int, List[str]]:
    pts, notes = 0, []
    score = w.get("readiness_score")
    if score is not None:
        if score < 25:
            pts += 2
            notes.append(f"Garmin Training Readiness {score} (poor)")
        elif score < 50:
            pts += 1
            notes.append(f"Garmin Training Readiness {score} (low)")
    rec = w.get("recovery_hours")
    if rec is not None and rec >= 36:
        pts += 1
        notes.append(f"{rec} h of recovery time left")
    flags = _recovery_flags(w)
    if score is not None:
        if len(flags) >= 2:
            pts += 1
            notes.append(", ".join(flags))
        elif flags and not pts:
            notes.append(flags[0])
    elif flags:
        pts += 2 if len(flags) >= 3 else 1
        notes.append(", ".join(flags))
    trend = _trend_flags(w)
    if trend:
        notes.append(", ".join(trend))
        if len(trend) >= 2 or (not flags and score is None):
            pts += 1  # accumulated fatigue: Readiness reacts to last night, this looks at the days behind it
    if pts == 0 and not flags and not trend and score is not None and score >= 75 and (w.get("body_battery_wake") or 100) >= 60:
        pts = -1
        notes.append(f"well recovered (Training Readiness {score})")
    return pts, notes


def _weekly_load_points(weekly: Optional[Dict[str, Any]]) -> Tuple[int, List[str]]:
    """Running load of the last 7 days vs the runner's usual week (acute:chronic)."""
    if not weekly or not weekly.get("ratio"):
        return 0, []
    r = weekly["ratio"]
    if r >= 1.5:
        return 1, [f"running load this week {r:.1f}x your usual"]
    return 0, []


def _bad_night(w: Optional[Dict[str, Any]]) -> bool:
    """Woke up with far less energy than usual: no progression on leg days, whatever the rest says."""
    if not w or w.get("body_battery_wake") is None:
        return False
    bb, base = w["body_battery_wake"], (w.get("baseline") or {}).get("body_battery_wake")
    return bb < 40 or bool(base and bb <= base - 30)


def run_volume_lookup(db: Session, start: date, today: date) -> Callable[[date], Optional[float]]:
    """day -> running km of its week (done + still planned) divided by his usual week: last week or the
    mean of the last 4, whichever is higher (after a light week, going back to normal is not a jump)."""
    first = start - timedelta(days=start.weekday() + 28)
    last = today + timedelta(days=14)
    done: Dict[date, float] = {}
    for a in (db.query(Activity)
              .options(selectinload(Activity.running))
              .filter(Activity.activity_type == "RUNNING")
              .filter(Activity.start_time_local >= datetime.combine(first, datetime.min.time()))
              .filter(Activity.start_time_local <= datetime.combine(today, datetime.max.time()))):
        if a.running and a.running.distance_meters:
            d = a.start_time_local.date()
            done[d] = done.get(d, 0.0) + a.running.distance_meters / 1000.0
    planned: Dict[date, float] = {}
    for p in db.query(PlannedRun).filter(PlannedRun.run_date >= today, PlannedRun.run_date <= last):
        try:
            planned[p.run_date] = float(json.loads(p.workout_json or "{}").get("distance_km") or 0)
        except (ValueError, TypeError):
            continue

    def lookup(day: date) -> Optional[float]:
        monday = day - timedelta(days=day.weekday())
        past = [sum(done.get(monday - timedelta(days=7 * w + i), 0.0) for i in range(1, 8)) for w in range(4)]
        before = max(past[0], sum(past) / 4) if past[0] else 0.0
        if before <= 0:
            return None
        week = [monday + timedelta(days=i) for i in range(7)]
        return sum(done[d] if d in done else planned.get(d, 0.0) for d in week) / before

    return lookup


def _level(score: int) -> Dict[str, str]:
    key = max(k for k in LEVELS if k <= score)
    code, label = LEVELS[key]
    return {"level": code, "label": label}


def load_score(
    runs: Dict[date, Dict[str, Any]], day: date, split: Optional[str], wellness: Optional[Dict[str, Any]] = None,
    weekly: Optional[Dict[str, Any]] = None,
    gym_yesterday: Optional[List[str]] = None,
    volume: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Running fatigue for a gym split on `day` (0 = fresh). Only legs/glutes are affected.
    Done runs count by how hard they really were for the runner; `wellness` (Garmin
    Training Readiness of that day) adds points when recovery is poor.
    """
    notes: List[str] = []
    score = 0
    before, same, after = runs.get(day - timedelta(days=1)), runs.get(day), runs.get(day + timedelta(days=1))
    race_soon = any((runs.get(day + timedelta(days=i)) or {}).get("kind") == "race" for i in (1, 2))
    if split in LOWER_BODY_SPLITS:
        for entry, when in ((before, "yesterday"), (same, "the same day")):
            if not entry:
                continue
            pts = _run_weight(entry)
            score += pts
            how = f" ({entry['effort_label'].lower()})" if entry.get("effort_label") else ""
            if pts or entry.get("source") == "planned":
                notes.append(f"{entry['label']} {when}{how}")
        if before and before.get("source") == "done" and before.get("performance") == "below" and _run_weight(before) < 2:
            score += 1
            notes.append("yesterday's run was below your usual level (fatigue sign)")
        k_pts, k_notes = _weekly_load_points(weekly)
        score += k_pts
        notes.extend(k_notes)
        later = runs.get(day + timedelta(days=2))
        if after and (after["hard"] or after.get("week_long")):
            score += 1
            notes.append(f"{'Long run of the week' if after.get('week_long') else after['label']} tomorrow")
        elif later and later.get("week_long"):
            score += 1
            notes.append("Long run of the week in 2 days")
        if volume and volume >= VOLUME_BUILD_RATIO:
            score += 1
            notes.append(f"running volume up {round((volume - 1) * 100)}% over your usual week")
        if race_soon:
            score += 2
            notes.append("race in the next 2 days")
    elif same and same["kind"] in ("long", "race"):
        notes.append(f"{same['label']} the same day (upper body, running doesn't change the loads)")
    # The same muscles trained yesterday in the gym (legs -> glutes, chest/triceps -> shoulders...)
    if gym_yesterday:
        score += 1
        notes.append(f"{', '.join(gym_yesterday)} already trained yesterday")
    # Sleep, HRV, Body Battery, resting HR, stress and Training Readiness are whole-body signals:
    # they count for every split (running fatigue above only for legs/glutes).
    w_pts, w_notes = _wellness_points(wellness)
    score += w_pts
    notes.extend(w_notes)
    score = max(0, score)
    lower = split in LOWER_BODY_SPLITS
    if lower and score < 2 and _bad_night(wellness):
        score = 2
        notes.append("rough night: no progression on a leg day")
    return {"score": score, **_level(score), "notes": notes, "lower_body": lower}


def _tired_sets(sets: int, exercise_key: Optional[str], level: str) -> int:
    """Leg day while tired: single-leg work (lunges, step-ups: the sorest) goes down to 2 sets,
    anything with 4 or more loses one."""
    if any(w in (exercise_key or "").upper() for w in SINGLE_LEG_WORDS):
        return min(sets, SINGLE_LEG_TIRED_SETS)
    return sets - 1 if sets >= 4 else sets


def apply_running_context(suggestion: Dict[str, Any], ctx: Dict[str, Any], last_weight: float, last_reps: List[int],
                          exercise_key: Optional[str] = None) -> Dict[str, Any]:
    """Adjusts one exercise suggestion for running fatigue. Returns a new dict."""
    s = dict(suggestion)
    level = ctx["level"]
    if level == "fresh" or not ctx["notes"]:
        return s
    why = ", ".join(ctx["notes"])
    original = {"action": s["action"], "weight": s["suggested_weight"], "reps": s["suggested_reps"]}
    inc = s.get("increment") or 5.0
    reasons = list(s["reasons"])
    # Start from the weight he has really proven (engine's working weight), never from a session
    # that was already cut for fatigue: otherwise every tired day cuts again (90 -> 85 -> 80 ...).
    work_w = s.get("working_weight") if s.get("working_weight") is not None else last_weight
    work_reps = s.get("working_reps") or last_reps
    # never suggest more than the normal plan would (e.g. a planned deload stays a deload)
    hold_w = min(work_w, s["suggested_weight"]) if s["suggested_weight"] > 0 else work_w

    if level == "caution":
        reasons.append(f"Fatigue: {why}. Keep the plan but leave 1-2 reps in reserve.")
    elif level == "fatigued" and work_w > 0:
        if s["action"] in ("INCREASE_WEIGHT", "RETRY_WEIGHT", "ADD_REPS"):
            lo, hi = min(work_reps or [0]), max(work_reps or [0])
            s.update({
                "action": "HOLD",
                "headline": f"= {hold_w:g} lb",
                "suggested_weight": hold_w,
                "suggested_reps": f"{lo}-{hi}" if lo != hi else f"{hi}",
            })
        reasons.append(f"Fatigue: {why}. No progression today: hold {hold_w:g} lb with 2 reps in reserve. "
                       "Next time you are fresh the normal progression continues from your working weight.")
    elif level == "heavy" and work_w > 0:
        # the more tired, the bigger the cut (~5% / 10% / 15%), always in whole 5/10 lb steps
        pct = 0.05 if ctx.get("score", 4) <= 4 else 0.10 if ctx.get("score", 4) == 5 else 0.15
        new_w = max(round(hold_w - step_drop(hold_w, pct, inc), 1), 0.0)
        min_w = s.get("min_weight") or 0.0
        if min_w and new_w < min_w:
            new_w = min_w
        sets = s.get("suggested_sets") or 0
        s.update({
            "action": "DELOAD",
            "headline": f"⬇ {new_w:g} lb",
            "suggested_weight": new_w,
            "suggested_reps": s["suggested_reps"],
            "suggested_sets": _tired_sets(sets, exercise_key, level) if ctx.get("lower_body") else sets - 1 if sets >= 4 else sets,
        })
        reasons.append(f"Fatigue: {why}. One lighter day only ({new_w:g} lb, one set less, 2-3 reps in reserve). "
                       f"It doesn't change your working weight: next fresh day starts again from {work_w:g} lb.")
    else:
        reasons.append(f"Fatigue: {why}. Take it easy and stop 2 reps short of failure.")

    sets_before = suggestion.get("suggested_sets") or 0
    if level == "fatigued" and ctx.get("lower_body") and sets_before and s["action"] != "SKIP":
        fewer = _tired_sets(sets_before, exercise_key, level)
        if fewer < sets_before:
            s["suggested_sets"] = fewer
            reasons.append(f"Tired legs: {fewer} sets instead of {sets_before}.")

    s["reasons"] = reasons
    changed = ((s["action"], s["suggested_weight"], s["suggested_reps"]) != (original["action"], original["weight"], original["reps"])
               or s.get("suggested_sets") != suggestion.get("suggested_sets"))
    s["running_adjustment"] = {
        "level": level,
        "label": ctx["label"],
        "notes": ctx["notes"],
        "changed": changed,
        "original": original if changed else None,
    }
    return s


def _load_part(split: str) -> str:
    """The part of a (possibly combined) day that decides its running fatigue: the leg/glute one."""
    parts = parts_of(split)
    return next((p for p in parts if p in LOWER_BODY_SPLITS), parts[0] if parts else split)


def run_days(db: Session, monday: date, runs: Dict[date, Dict[str, Any]]) -> set:
    """
    The week's running days: those with a run done or planned. With nothing planned for the week yet, the
    weekdays he usually runs (2 of the last 3 weeks) count too.
    """
    days = {d for d in runs if monday <= d <= monday + timedelta(days=6)}
    planned = db.query(PlannedRun).filter(PlannedRun.run_date >= monday, PlannedRun.run_date <= monday + timedelta(days=6)).first()
    if planned is None:
        past = (
            db.query(Activity)
            .filter(Activity.activity_type == "RUNNING")
            .filter(Activity.start_time_local >= datetime.combine(monday - timedelta(weeks=3), datetime.min.time()))
            .filter(Activity.start_time_local < datetime.combine(monday, datetime.min.time()))
            .all()
        )
        seen: Dict[int, set] = {}
        for a in past:
            d = a.start_time_local.date()
            seen.setdefault(d.weekday(), set()).add(d)
        days |= {monday + timedelta(days=w) for w, dates in seen.items() if len(dates) >= 2}
    return days


def _why(d: date, split: str, options: Dict[Tuple[date, str], tuple], runs: Dict[date, Dict[str, Any]],
         last_trained: Optional[Dict[str, date]]) -> List[str]:
    """What tipped the balance: the chosen session against the best week with another one on that day."""
    main = next((p for p in parts_of(split) if (d, p) in options), None)
    if main is None:
        return []
    names = meta_for(split)["short"]
    others = sorted((c, s) for (day, s), c in options.items() if day == d and s not in parts_of(split))
    out: List[str] = []
    if not others:
        out.append("it is the only one left this week")
    else:
        mine, (cost, other) = options[(d, main)], others[0]
        reason = next((i for i in range(len(mine)) if mine[i] != cost[i]), None)
        if reason == 0:
            out.append("this way more sessions fit in the week")
        elif reason == 1:
            day2 = next((day for (day, s), c in sorted(options.items()) if s == main and day != d and c == cost), None)
            tired = load_score(runs, day2, main)["notes"] if day2 else []
            out.append(f"{names} on {day2.strftime('%A')} would be more tiring ({', '.join(tired).lower()})" if tired
                       else "it is the order with the least fatigue from your runs")
        elif reason == 2:
            out.append("it leaves a rest day between sessions")
        elif reason == 3:
            out.append("it is the one you have gone longest without training")
    when = max((x for x in ((last_trained or {}).get(p) for p in parts_of(split)) if x), default=None)
    if when:
        out.append(f"last done {(d - when).days} days before")
    return out


def plan_week(
    db: Session,
    today: date,
    rotation: List[str],
    done_this_week: Dict[str, date],
    trained_today: bool,
    cycle_for: Optional[Callable[[date], Optional[str]]] = None,
    gym_weekdays: Optional[Tuple[int, ...]] = None,
    fixed: Optional[Dict[date, Optional[str]]] = None,
    last_trained: Optional[Dict[str, date]] = None,
    skip_run_days: bool = False,
    extra_if_free: bool = False,
) -> Dict[str, Any]:
    """
    Suggests on which remaining weekday each pending split goes, keeping
    leg/glute days away from hard runs; ties keep the usual rotation order
    and the earliest days.

    With `cycle_for` (day -> split) the order is the rolling rotation instead:
    each free weekday gets the split the rotation says, and runs only show up
    as the per-day `load` flag.
    """
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    runs = get_runs(db, monday - timedelta(days=1), sunday + timedelta(days=2), today)

    busy_days = set(done_this_week.values())
    first = today + timedelta(days=1) if trained_today else today
    # days the user decided himself (a split, two combined, or None = rest): the planner works around them
    fixed = {d: k for d, k in (fixed or {}).items() if d >= first and d not in busy_days}
    fixed_parts = {p for k in fixed.values() for p in parts_of(k)}
    pending = [k for k in rotation if k not in done_this_week and k not in fixed_parts]
    free_days = [
        monday + timedelta(days=i)
        for i in (gym_weekdays or GYM_WEEKDAYS)
        if monday + timedelta(days=i) >= first and monday + timedelta(days=i) not in busy_days
        and monday + timedelta(days=i) not in fixed
    ]
    lower_days = {dd for s, dd in done_this_week.items() if s in LOWER_BODY_SPLITS}
    lower_days |= {d for d, k in fixed.items() if any(p in LOWER_BODY_SPLITS for p in parts_of(k))}
    gym_days = set(busy_days) | set(d for d, k in fixed.items() if k)
    if skip_run_days:  # his rule: a running day is only for running (he has no time for both)
        running = run_days(db, monday, runs)
        free_days = [d for d in free_days if d not in running]

    best: Optional[tuple] = None
    options: Dict[Tuple[date, str], tuple] = {}  # best week found with each session on each day
    if cycle_for is not None:
        free_days_cycle = {d: cycle_for(d) for d in free_days}
        free_days, pending = [], []
    k = min(len(pending), len(free_days))
    if last_trained is not None:  # auto: the session left longest untrained goes first (a skipped one carries over)
        ranked = sorted(rotation, key=lambda s: (last_trained.get(s) or date.min, rotation.index(s)))
        order = {s: i for i, s in enumerate(ranked)}
    else:
        order = {s: i for i, s in enumerate(rotation)}
    for days in combinations(free_days, k):
        for splits in permutations(pending, k):
            fatigue = sum(load_score(runs, d, s)["score"] for d, s in zip(days, splits))
            # legs/glutes the day after another lower-body day: no rest for the legs
            lowers = lower_days | {d for d, s in zip(days, splits) if s in LOWER_BODY_SPLITS}
            fatigue += sum(1 for d, s in zip(days, splits) if s in LOWER_BODY_SPLITS and (d - timedelta(days=1)) in lowers)
            # tired for real (a hard run already done yesterday) counts more than a run still to come
            fatigue += sum(1 for d, s in zip(days, splits) if s in LOWER_BODY_SPLITS
                           and (runs.get(d - timedelta(days=1)) or {}).get("source") == "done"
                           and (runs.get(d - timedelta(days=1)) or {}).get("effort") == "hard")
            used = gym_days | set(days)
            back_to_back = sum(1 for d in days if (d - timedelta(days=1)) in used) + sum(1 for d in days if (d + timedelta(days=1)) in gym_days)
            inversions = sum(1 for i in range(k) for j in range(i + 1, k) if order[splits[i]] > order[splits[j]])
            lateness = sum((d - first).days for d in days)
            # as many sessions as possible: upper-body ones can share a day, legs and glutes need their own
            uppers_out = sum(1 for p in pending if p not in splits and p not in LOWER_BODY_SPLITS)
            upper_spots = sum(1 for s in splits if s not in LOWER_BODY_SPLITS)
            covered = k + min(uppers_out, upper_spots) if cycle_for is None else k
            cost = (-covered, fatigue, back_to_back, inversions, lateness)
            for d, s in zip(days, splits):
                if (d, s) not in options or cost < options[(d, s)]:
                    options[(d, s)] = cost
            if best is None or cost < best[0]:
                best = (cost, list(zip(days, splits)))
    assigned: Dict[date, str] = dict(best[1]) if best else {}
    if cycle_for is not None:
        assigned = {d: s for d, s in free_days_cycle.items() if s}
        pending = [k for k in rotation if k not in done_this_week]
    else:
        # too tired for a leg/glute session that day (very tired): rest instead, it carries over to next week
        assigned = {d: s for d, s in assigned.items() if not (s in LOWER_BODY_SPLITS and load_score(runs, d, s)["score"] >= 4)}
        assigned.update({d: k for d, k in fixed.items() if k})
        # more pending sessions than free days: upper-body ones share a day (chest + back...)
        for s in [p for p in pending if p not in assigned.values()]:
            if s in LOWER_BODY_SPLITS:
                continue
            spots = [d for d, v in assigned.items() if d not in fixed and len(parts_of(v)) == 1 and v not in LOWER_BODY_SPLITS]
            if spots:
                d = min(spots, key=lambda x: (load_score(runs, x, s)["score"], x))
                assigned[d] = combo_key([assigned[d], s])
        # a gym day left over (no run, no session): one upper reinforcement a week, after something is done
        if extra_if_free and done_this_week and "extra" not in done_this_week:
            spare = [d for d in free_days if d not in assigned]
            if spare:
                assigned[spare[0]] = "extra"

    days_out = []
    for i in range(7):
        d = monday + timedelta(days=i)
        done_split = combo_key([s for s, dd in done_this_week.items() if dd == d]) or None
        split = done_split or assigned.get(d)
        gym = None
        if split:
            meta = meta_for(split)
            gym = {
                "split": split,
                "short": meta["short"],
                "emoji": meta["emoji"],
                "status": "done" if done_split else "suggested",
                "load": load_score(runs, d, _load_part(split)),
            }
        days_out.append({
            "date": d.isoformat(),
            "weekday": d.strftime("%a"),
            "is_today": d == today,
            "is_past": d < today,
            "run": runs.get(d),
            "gym": gym,
            "why": _why(d, split, options, runs, last_trained) if best and split and not done_split and d not in fixed else [],
        })
    return {
        "days": days_out,
        "assigned": {d.isoformat(): s for d, s in assigned.items()},
        "unscheduled": [s for s in pending if not any(s in parts_of(v) for v in assigned.values())],
    }


def suggested_split_for(week: Dict[str, Any], day: date) -> Optional[str]:
    return week["assigned"].get(day.isoformat())


def planned_run_dict(r: PlannedRun) -> Dict[str, Any]:
    import json as _json

    out = {"date": r.run_date.isoformat(), "kind": r.kind, "note": r.note,
           **{k: RUN_KINDS[r.kind][k] for k in ("label", "emoji", "hard")}}
    if r.workout_json:
        out["session"] = _json.loads(r.workout_json)
        out["title"] = r.title
        out["sent"] = r.garmin_workout_id is not None and r.sent_at is not None
        out["sent_at"] = r.sent_at.isoformat() + "Z" if r.sent_at else None
        out["send_error"] = r.send_error
    return out


def planned_runs_payload(db: Session, start: date, end: date) -> List[Dict[str, Any]]:
    rows = db.query(PlannedRun).filter(PlannedRun.run_date >= start, PlannedRun.run_date <= end).order_by(PlannedRun.run_date).all()
    return [planned_run_dict(r) for r in rows]


def replace_planned_runs(db: Session, start: date, end: date, runs: List[Dict[str, Any]]) -> None:
    """
    Sets the planned runs for [start, end]: days not in `runs` are cleared. Days that
    stay keep their pasted session / Garmin workout (only the kind/note change).
    """
    wanted = {r["date"]: r for r in runs if start <= r["date"] <= end}
    for row in db.query(PlannedRun).filter(PlannedRun.run_date >= start, PlannedRun.run_date <= end).all():
        if row.run_date not in wanted:
            db.delete(row)
            continue
        r = wanted.pop(row.run_date)
        row.kind = r["kind"]
        if r.get("note") is not None:
            row.note = r.get("note") or None
    for d, r in wanted.items():
        db.add(PlannedRun(run_date=d, kind=r["kind"], note=(r.get("note") or None)))
    db.flush()


def planned_sessions_by_day(db: Session, start: date, end: date, today: Optional[date] = None) -> Dict[str, Dict[str, Any]]:
    """Pasted sessions still to run (today included), for the main calendar."""
    import json as _json

    today = today or date.today()
    out: Dict[str, Dict[str, Any]] = {}
    rows = db.query(PlannedRun).filter(PlannedRun.run_date >= max(start, today), PlannedRun.run_date <= end).all()
    for r in rows:
        if not r.workout_json:
            continue
        s = _json.loads(r.workout_json)
        out[r.run_date.isoformat()] = {
            "title": r.title or s.get("title"),
            "kind": r.kind,
            "label": RUN_KINDS.get(r.kind, RUN_KINDS["easy"])["label"],
            "emoji": RUN_KINDS.get(r.kind, RUN_KINDS["easy"])["emoji"],
            "distance_km": s.get("distance_km") or None,
            "estimated_minutes": s.get("estimated_minutes") or None,
            "sent": r.sent_at is not None and r.garmin_workout_id is not None,
        }
    return out
