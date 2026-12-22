"""
Next-Session Recommendations (double progression)
=================================================
Rule-based, transparent suggestions built only from the user's own history.
Warm-up sets are excluded (see workouts/sets.py).

Model: work inside a rep range at a fixed weight. When every working set at
the top weight reaches the top of the range, add weight and start again at the
bottom of the range. Otherwise keep the weight and add a rep.

The last ~2 months of sessions are taken into account, not only the previous
one: a weight already handled in that window is retried sooner, and a weight
stuck for several sessions without rep gains triggers a small deload.
Weight steps per exercise come from workouts/increments.py.
"""

from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session, selectinload

from ..database.models import Activity, Exercise, StrengthExercise, StrengthWorkout
from ..workouts.increments import DEFAULT_INCREMENT_LB, min_weight, step_drop, weight_increment
from ..workouts.sets import set_signature
from ..workouts.units import weight_slips

LOOKBACK_DAYS = 60
STALL_SESSIONS = 3

REP_RANGES: List[Tuple[int, int]] = [(4, 6), (6, 8), (8, 12), (12, 15), (15, 20)]


def _rep_range(reps_at_top: List[int]) -> Tuple[int, int]:
    if not reps_at_top:
        return (8, 12)
    m = median(reps_at_top)
    for lo, hi in REP_RANGES:
        if m <= hi:
            return (lo, hi)
    return REP_RANGES[-1]


def _fmt_w(w: float) -> str:
    return f"{w:g}"


def _session_summary(se: StrengthExercise, when) -> Dict[str, Any]:
    weights, reps = set_signature(se)
    top = max(weights) if weights else 0.0
    reps_at_top = [r for w, r in zip(weights, reps) if w == top]
    warmups = sum(1 for s in se.sets if (s.set_type or "").upper() == "WARMUP")
    return {
        "date": when.date().isoformat() if when else None,
        "weight": top,
        "reps_at_top": reps_at_top,
        "sets": [{"weight": w, "reps": r} for w, r in zip(weights, reps)],
        "working_sets": len(weights),
        "warmup_sets": warmups,
        "volume": round(sum(w * r for w, r in zip(weights, reps)), 1),
    }


def recent_sessions(db: Session, exercise_id: int, limit: int = 4, before=None) -> List[Tuple[StrengthExercise, Any]]:
    q = (
        db.query(StrengthExercise, Activity.start_time_local)
        .options(selectinload(StrengthExercise.sets))  # one query for all sets, not one per session
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id == exercise_id)
    )
    if before is not None:
        q = q.filter(Activity.start_time_local < before)
    return without_slips(q.order_by(Activity.start_time_local.desc()).limit(limit).all())


def without_slips(rows: List[Tuple[StrengthExercise, Any]]) -> List[Tuple[StrengthExercise, Any]]:
    """An impossible jump in weight (unit or typing error) never becomes the next target."""
    n = weight_slips([se.best_weight_kg or 0.0 for se, _ in rows])
    if n:  # kept on the first good session, so the app can say what it left out
        rows[n][0].ignored_slips = [{"date": when.date().isoformat(), "weight": se.best_weight_kg} for se, when in rows[:n]]
    return rows[n:]


def recent_sessions_many(db: Session, exercise_ids: List[int], before=None, limit: int = 300) -> Dict[int, List[Tuple[StrengthExercise, Any]]]:
    """recent_sessions for several exercises with one query (plus one for the sets)."""
    q = (
        db.query(StrengthExercise, Activity.start_time_local)
        .options(selectinload(StrengthExercise.sets))
        .join(StrengthWorkout, StrengthExercise.workout_id == StrengthWorkout.id)
        .join(Activity, StrengthWorkout.activity_id == Activity.id)
        .filter(StrengthExercise.exercise_id.in_(exercise_ids))
    )
    if before is not None:
        q = q.filter(Activity.start_time_local < before)
    out: Dict[int, List[Tuple[StrengthExercise, Any]]] = {i: [] for i in exercise_ids}
    for se, when in q.order_by(Activity.start_time_local.desc()).all():
        if len(out[se.exercise_id]) < limit:
            out[se.exercise_id].append((se, when))
    return {k: without_slips(v) for k, v in out.items()}


def history_sessions(db: Session, exercise_id: int, before=None) -> List[Tuple[StrengthExercise, Any]]:
    """Sessions of the last LOOKBACK_DAYS before `before` (newest first); at least the last 4."""
    return recent_window(recent_sessions(db, exercise_id, limit=20, before=before), before)


def recent_window(rows: List[Tuple[StrengthExercise, Any]], before=None) -> List[Tuple[StrengthExercise, Any]]:
    """history_sessions out of rows already loaded (newest first)."""
    ref = before or datetime.now()
    rows = rows[:20]
    since = ref - timedelta(days=LOOKBACK_DAYS)
    window = [r for r in rows if r[1] is not None and r[1] >= since]
    return window if len(window) >= 4 else rows[:4]


def long_history_sessions(db: Session, exercise_id: int, before=None, limit: int = 300) -> List[Tuple[StrengthExercise, Any]]:
    """Every session of the exercise (newest first, capped): for max/min/best strength and breaks."""
    return recent_sessions(db, exercise_id, limit=limit, before=before)


def with_reps(sessions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drops sessions logged without reps (watch glitch): they say nothing about progress."""
    return [s for s in sessions if any(r > 0 for r in s["reps_at_top"])] or sessions


def _e1rm(weight: float, reps: int) -> float:
    return weight * (1 + reps / 30.0) if weight > 0 else 0.0


def _history(sessions: List[Dict[str, Any]], weight: float, lo: int) -> Dict[str, Any]:
    """Two-month context: best credible weight, sessions stuck at the current weight, strength trend."""
    best = None
    for s in sessions:
        if s["weight"] > 0 and max(s["reps_at_top"] or [0]) >= lo and (best is None or s["weight"] > best["weight"]):
            best = s
    streak = 0
    for s in sessions:
        if s["weight"] != weight:
            break
        streak += 1
    e1 = [max((_e1rm(s["weight"], r) for r in s["reps_at_top"]), default=0.0) for s in sessions]
    trend = round((e1[0] - e1[-1]) / e1[-1] * 100, 1) if len(e1) > 1 and e1[-1] > 0 else None
    return {
        "sessions": len(sessions),
        "since": sessions[-1]["date"],
        "best_weight": best["weight"] if best else None,
        "best_date": best["date"] if best else None,
        "sessions_at_current_weight": streak,
        "e1rm_change_pct": trend,
    }


FATIGUE_LEVELS = ("fatigued", "heavy", "injury")  # "injury": done lighter while an injury limited it
DIP_TOLERANCE = 0.97  # a fatigue-day session within 3% of his best e1RM still counts as real progress data
BREAK_DAYS = 28       # this long without an exercise = a real break (detraining), not a skipped week
STALE_DIPS = 3        # this many lighter sessions in a row, with the reference this old
STALE_REFERENCE_DAYS = 28  # = that weight is no longer his level
LONG_BEST_DAYS = 180  # "your level" for climbing back: best credible weight of the last ~6 months

# days without the exercise -> share of the working weight to start from (rounded down to the plates)
BREAK_FACTORS = ((112, 0.70), (56, 0.80), (BREAK_DAYS, 0.90))


def _d(iso: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def _best_e1rm(s: Dict[str, Any]) -> float:
    return max((_e1rm(s["weight"], r) for r in s["reps_at_top"]), default=0.0)


def drop_fatigue_dips(sessions: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Sessions done on a fatigue day (s["fatigue"] = fatigued/heavy: hard run, poor recovery) that
    came out weaker than what he had already shown are not his real level: they were lighter on
    purpose (the app itself told him to go lighter). Using them as "last time" made every fatigue
    day cut the loads again from an already-cut weight (245 -> 235 -> 225 ...).
    After a break (BREAK_DAYS) the comparison starts over: a lower weight then is real detraining.
    Returns (kept, dropped), both newest first. Sessions without a fatigue tag are always kept.
    """
    kept_old_first: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    best = 0.0
    prev_day: Optional[date] = None
    for s in reversed(sessions):
        day = _d(s.get("date"))
        if prev_day and day and (day - prev_day).days >= BREAK_DAYS:
            best = 0.0
        prev_day = day or prev_day
        e1 = _best_e1rm(s)
        if s.get("fatigue") in FATIGUE_LEVELS and s["weight"] > 0 and best > 0 and e1 < best * DIP_TOLERANCE:
            dropped.append(s)
            continue
        kept_old_first.append(s)
        best = max(best, e1)
    kept = list(reversed(kept_old_first))
    if not kept:  # never happens (the oldest one is always kept), but stay safe
        return sessions, []
    dropped = list(reversed(dropped))
    # Weeks of lighter sessions: don't jump back to a weight he has not touched since. The best of
    # the recent ones becomes the reference again (not simply the last, which would ratchet down).
    recent = sessions[:STALE_DIPS]
    last_day, ref_day = _d(sessions[0].get("date")), _d(kept[0].get("date"))
    if (len(recent) == STALE_DIPS and all(s in dropped for s in recent)
            and last_day and ref_day and (last_day - ref_day).days >= STALE_REFERENCE_DAYS):
        real = max(recent, key=lambda s: round(_best_e1rm(s)))  # ties: the newest
        # heavier ones from before must not count as "last time" (it would retry that weight)
        kept = [real] + [s for s in kept if s["weight"] <= real["weight"]]
        dropped = [s for s in dropped if s is not real]
    return kept, dropped


def all_time_stats(long_history: List[Dict[str, Any]], today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Everything he has ever done on this exercise (newest first): max, min, best strength, trend."""
    work = [s for s in long_history if s["weight"] > 0 and any(r > 0 for r in s["reps_at_top"])]
    if not work:
        return None
    best_w = max(work, key=lambda s: (s["weight"], max(s["reps_at_top"])))
    best_e = max(work, key=_best_e1rm)
    min_w = min(work, key=lambda s: s["weight"])
    ref = today or _d(work[0]["date"]) or date.today()
    recent = [s for s in work if (_d(s["date"]) or ref) >= ref - timedelta(days=90)]
    older = [s for s in work if (_d(s["date"]) or ref) < ref - timedelta(days=90)]
    trend = None
    if recent and older:
        r_best, o_best = max(map(_best_e1rm, recent)), max(map(_best_e1rm, older))
        trend = round((r_best - o_best) / o_best * 100, 1) if o_best else None
    return {
        "sessions": len(long_history),
        "first_date": long_history[-1]["date"],
        "max_weight": best_w["weight"],
        "max_weight_reps": max(best_w["reps_at_top"]),
        "max_weight_date": best_w["date"],
        "min_weight": min_w["weight"],
        "min_weight_date": min_w["date"],
        "best_e1rm": round(_best_e1rm(best_e), 1),
        "best_e1rm_date": best_e["date"],
        "last_90d_vs_before_pct": trend,  # best strength of the last 3 months vs everything before
    }


def _long_best(long_history: List[Dict[str, Any]], ref: date, lo: int) -> Optional[Dict[str, Any]]:
    """Best credible weight (reps >= bottom of the range) of the last LONG_BEST_DAYS."""
    best = None
    for s in long_history:
        day = _d(s["date"])
        if not day or day < ref - timedelta(days=LONG_BEST_DAYS) or s["weight"] <= 0:
            continue
        if max(s["reps_at_top"] or [0]) >= lo and (best is None or s["weight"] > best["weight"]):
            best = s
    return best


def _break_adjustment(result: Dict[str, Any], latest: Dict[str, Any], gap: int, inc: float) -> None:
    """Back after `gap` days without the exercise: start lighter (or hold) and climb back."""
    weeks = gap // 7
    work_w = result["working_weight"]
    reps = list(latest["reps_at_top"])
    if gap < 14:
        return
    if gap < BREAK_DAYS:
        if result["action"] in ("INCREASE_WEIGHT", "RETRY_WEIGHT") and work_w > 0:
            result.update({"action": "HOLD", "headline": f"= {_fmt_w(work_w)} lb", "suggested_weight": work_w})
            result["reasons"] = [f"{weeks} weeks since you last did it: same weight as last time before going up again."] + result["reasons"]
        result["comeback"] = {"days_off": gap, "factor": 1.0}
        return
    factor = next(f for d, f in BREAK_FACTORS if gap >= d)
    if work_w <= 0:  # bodyweight: fewer reps instead of less weight
        target = max(1, min(reps) - 2) if reps else 1
        result.update({"action": "DELOAD", "headline": f"{target} reps (back after {weeks} weeks)",
                       "suggested_reps": f"{target}"})
    else:
        # the break replaces any other cut (a stall deload on top of it would cut twice)
        base = work_w
        new_w = max(round(base - step_drop(base, 1 - factor, inc), 1), 0.0)  # whole 5/10 lb steps
        lo_r, hi_r = (min(reps), max(reps)) if reps else (8, 10)
        result.update({
            "action": "DELOAD",
            "headline": f"⬇ {_fmt_w(new_w)} lb (back after {weeks} weeks)",
            "suggested_weight": new_w,
            "suggested_reps": f"{lo_r}-{hi_r}" if lo_r != hi_r else f"{hi_r}",
        })
        result["reasons"] = [
            f"{weeks} weeks without this exercise: start at ~{round(factor * 100)}% of your {_fmt_w(work_w)} lb "
            f"({_fmt_w(new_w)} lb) with 2-3 reps in reserve. If it feels easy, the next sessions go back up quickly."
        ] + result["reasons"]
    result["comeback"] = {"days_off": gap, "factor": factor, "pre_break_weight": work_w}


def _ramp_back(result: Dict[str, Any], kept: List[Dict[str, Any]], long_history: List[Dict[str, Any]], inc: float, lo: int) -> None:
    """
    First session(s) after a break went fine: climb back to the pre-break weight in big steps
    (muscle memory) instead of +1 step per week.
    """
    latest = kept[0]
    day = _d(latest["date"])
    older = [s for s in long_history if _d(s["date"]) and day and _d(s["date"]) < day]
    if not older or latest["weight"] <= 0:
        return
    # the break: the most recent gap >= BREAK_DAYS between consecutive sessions, at most 3 sessions back
    chain = [latest] + [s for s in long_history if _d(s["date"]) and day and _d(s["date"]) < day]
    pre = None
    for k in range(min(3, len(chain) - 1)):
        a, b = _d(chain[k]["date"]), _d(chain[k + 1]["date"])
        if a and b and (a - b).days >= BREAK_DAYS:
            pre = chain[k + 1]
            break
    if pre is None or pre["weight"] <= latest["weight"]:
        return
    lo = _rep_range(pre["reps_at_top"] or [0])[0]  # his usual range before the break
    if min(latest["reps_at_top"] or [0]) < lo:
        # the comeback weight was still hard: stay there (never "retry" the old weight in one jump)
        if result["suggested_weight"] > latest["weight"]:
            result.update({"action": "HOLD", "headline": f"= {_fmt_w(latest['weight'])} lb",
                           "suggested_weight": latest["weight"]})
            result["reasons"] = ["Coming back from a break and last time was still hard: same weight once more."] + result["reasons"]
        return
    target = min(pre["weight"], round(latest["weight"] + 2 * inc, 1))
    result.update({
        "action": "INCREASE_WEIGHT",
        "headline": f"⬆ {_fmt_w(target)} lb",
        "suggested_weight": target,
        "suggested_reps": f"{lo}-{lo + 2}",
    })
    result["reasons"] = [
        f"Coming back from a break: before it you did {_fmt_w(pre['weight'])} lb ({pre['date']}). "
        f"Last time went well, so go to {_fmt_w(target)} lb."
    ] + result["reasons"]
    result["comeback"] = {"ramp_back_to": pre["weight"]}


def build_suggestion(
    sessions: List[Dict[str, Any]],
    increment: float = DEFAULT_INCREMENT_LB,
    today: Optional[date] = None,
    long_history: Optional[List[Dict[str, Any]]] = None,
    min_w: float = 0.0,
) -> Dict[str, Any]:
    """
    sessions: newest first (the last ~2 months), output of _session_summary, optionally tagged
    with "fatigue" (the fatigue level of that day, see analytics/plan.py).
    long_history: every session ever done on the exercise (newest first) for max/min/best and breaks.
    today: the day of the plan, to know how long it has been since the last time.
    """
    usable = with_reps(sessions)
    long_history = with_reps(long_history) if long_history else usable
    kept, dropped = drop_fatigue_dips(usable)
    latest = usable[0]
    ref_day = today or _d(latest["date"]) or date.today()
    lo_guess = _rep_range(kept[0]["reps_at_top"] or [0])[0]
    lb = _long_best(long_history, ref_day, lo_guess)
    result = _build_suggestion(kept, increment, long_best=lb)
    ref = kept[0]
    result["increment"] = increment
    # the weight/reps he has really proven: what fatigue adjustments start from (never a cut-down day)
    result["working_weight"] = ref["weight"]
    result["working_reps"] = list(ref["reps_at_top"])
    result["reference_date"] = ref["date"]
    result["history"]["all_time"] = all_time_stats(long_history, ref_day)
    if dropped and dropped[0] is usable[0]:
        d = dropped[0]
        reps = "-".join(str(r) for r in d["reps_at_top"])
        result["reasons"] = [
            f"Your last session ({d['date']}, {_fmt_w(d['weight'])} lb × {reps}) was a lighter day because of fatigue: "
            f"it doesn't lower your working weight. Reference: {ref['date']}."
        ] + result["reasons"]
        result["ignored_sessions"] = [{"date": x["date"], "weight": x["weight"], "fatigue": x.get("fatigue")} for x in dropped]

    last_day = _d(latest["date"])
    gap = (ref_day - last_day).days if last_day and today else 0
    result["days_since_last"] = gap if today else None
    if gap >= 14:
        _break_adjustment(result, latest, gap, increment)
    else:
        _ramp_back(result, kept, long_history, increment, lo_guess)
    _limit_jump(result, latest, usable, ref_day, increment)
    result["min_weight"] = min_w
    apply_min_weight(result, min_w)
    return result


MAX_JUMP = 0.20
RECENT_DAYS = 28


def _limit_jump(result: Dict[str, Any], latest: Dict[str, Any], sessions: List[Dict[str, Any]], ref_day: date, inc: float) -> None:
    """
    However strong he was months ago, the next weight is at most ~20% (or one step) over the last
    session, unless he already lifted it in the last 4 weeks.
    """
    now, target = latest["weight"], result.get("suggested_weight") or 0
    if now <= 0 or target <= now:
        return
    recent = max((s["weight"] for s in sessions if _d(s["date"]) and (ref_day - _d(s["date"])).days <= RECENT_DAYS), default=now)
    top = max(now + max(inc, int(now * MAX_JUMP / inc) * inc), recent)
    if target <= top:
        return
    result["suggested_weight"] = round(top, 1)
    result["headline"] = f"⬆ {_fmt_w(top)} lb"
    result["reasons"] = [f"One step at a time: {_fmt_w(top)} lb is the most to add over the {_fmt_w(now)} lb of your last session."
                         ] + result["reasons"]


def apply_min_weight(result: Dict[str, Any], min_w: float) -> Dict[str, Any]:
    """Barbell lifts never go under the empty bar: at the minimum, lighter means fewer reps instead."""
    if not min_w or result.get("suggested_weight", 0) <= 0 or result["suggested_weight"] >= min_w:
        return result
    result["suggested_weight"] = min_w
    if result.get("action") == "DELOAD":
        result["headline"] = f"⬇ {_fmt_w(min_w)} lb (empty bar)"
    else:
        result["headline"] = f"= {_fmt_w(min_w)} lb"
    note = f"{_fmt_w(min_w)} lb is the empty bar (minimum): stay there and make it easier with fewer reps / more reserve."
    if note not in result["reasons"]:
        result["reasons"] = list(result["reasons"]) + [note]
    return result


def _build_suggestion(sessions: List[Dict[str, Any]], inc: float, long_best: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    last = sessions[0]
    prev = sessions[1] if len(sessions) > 1 else None
    w = last["weight"]
    reps_top = last["reps_at_top"] or [0]
    n_sets = max(last["working_sets"], 1)
    lo, hi = _rep_range(reps_top + (prev["reps_at_top"] if prev and prev["weight"] == w else []))
    hist = _history(sessions, w, lo)
    best_w = hist["best_weight"] or 0.0
    reasons: List[str] = []
    last_str = f"{_fmt_w(w)} lb × " + "-".join(str(r) for r in reps_top) if w > 0 else "bodyweight × " + "-".join(str(r) for r in reps_top)

    # Bodyweight / assisted: progress reps only
    if w <= 0:
        lo_t, hi_t = min(reps_top) + 1, max(reps_top) + 1
        return {
            "action": "ADD_REPS",
            "headline": "+1 rep per set",
            "suggested_weight": 0.0,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo_t}-{hi_t}" if lo_t != hi_t else f"{hi_t}",
            "reasons": [f"Last time: {last_str}.", "Bodyweight exercise: add one rep per set."],
            "confidence": 0.6 if prev else 0.5,
            "history": hist,
        }

    all_top = all(r >= hi for r in reps_top) and len(reps_top) >= min(n_sets, 2)
    if all_top:
        new_w = round(w + inc, 1)
        reasons.append(f"Last time: {last_str} — every set reached {hi}+ reps.")
        reasons.append(f"Go up to {_fmt_w(new_w)} lb (+{_fmt_w(inc)}) and aim for {lo}-{lo + 2} reps.")
        if best_w >= new_w:
            reasons.append(f"You already handled {_fmt_w(best_w)} lb on {hist['best_date']}.")
        return {
            "action": "INCREASE_WEIGHT",
            "headline": f"⬆ {_fmt_w(new_w)} lb",
            "suggested_weight": new_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{lo + 2}",
            "reasons": reasons,
            "confidence": 0.9 if prev else 0.7,
            "history": hist,
        }

    if prev and w < prev["weight"]:
        reasons.append(f"Last time you dropped from {_fmt_w(prev['weight'])} to {_fmt_w(w)} lb ({last_str}).")
        target_w = prev["weight"]
        reasons.append(f"Try {_fmt_w(target_w)} lb again; if the first set falls below {lo} reps, stay at {_fmt_w(w)} lb.")
        return {
            "action": "RETRY_WEIGHT",
            "headline": f"↺ {_fmt_w(target_w)} lb",
            "suggested_weight": target_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{hi}",
            "reasons": reasons,
            "confidence": 0.7,
            "history": hist,
        }

    # Below his best weight (last 2 months, or last 6 months from the full history) and close to the
    # top of the range: go back up.
    climb = {"weight": best_w, "date": hist["best_date"], "when": "In the last 2 months"}
    if long_best and long_best["weight"] > best_w:
        climb = {"weight": long_best["weight"], "date": long_best["date"], "when": "In the last 6 months"}
    if climb["weight"] > w and len(reps_top) >= min(n_sets, 2) and all(r >= hi - 1 for r in reps_top):
        target_w = min(climb["weight"], round(w + inc, 1))
        reasons.append(f"Last time: {last_str}, close to the top of the {lo}-{hi} range.")
        reasons.append(f"{climb['when']} you did {_fmt_w(climb['weight'])} lb ({climb['date']}): go to {_fmt_w(target_w)} lb.")
        return {
            "action": "INCREASE_WEIGHT",
            "headline": f"⬆ {_fmt_w(target_w)} lb",
            "suggested_weight": target_w,
            "suggested_sets": n_sets,
            "suggested_reps": f"{lo}-{lo + 2}",
            "reasons": reasons,
            "confidence": 0.75,
            "history": hist,
        }

    # Reps falling at the same weight for several sessions (and not about to reach the top of the
    # range): step back once and rebuild. Only when one step is a small drop (<= ~10%), so light
    # dumbbell/cable work is held instead of cut by 20-30%.
    streak = hist["sessions_at_current_weight"]
    near_top = sum(reps_top) / len(reps_top) >= hi - 1
    # sessions on fatigue days (reps held back on purpose) are not a stall
    fresh_at_w = [x for x in sessions[:streak] if x.get("fatigue") not in FATIGUE_LEVELS]
    if len(fresh_at_w) >= STALL_SESSIONS and inc <= 0.1 * w and not near_top and last.get("fatigue") not in FATIGUE_LEVELS:
        first_at_w = sessions[streak - 1]
        if sum(reps_top) < sum(first_at_w["reps_at_top"]):
            new_w = round(w - step_drop(w, 0.10, inc), 1)  # ~10% back, in whole 5/10 lb steps
            reasons.append(f"{streak} sessions at {_fmt_w(w)} lb since {first_at_w['date']} without adding reps ({last_str}).")
            reasons.append(f"Drop to {_fmt_w(new_w)} lb, push every set to {hi} reps, then go back up.")
            return {
                "action": "DELOAD",
                "headline": f"⬇ {_fmt_w(new_w)} lb",
                "suggested_weight": new_w,
                "suggested_sets": n_sets,
                "suggested_reps": f"{hi - 1}-{hi}",
                "reasons": reasons,
                "confidence": 0.65,
                "history": hist,
            }

    min_r, max_r = min(reps_top), max(reps_top)
    target_lo = min(min_r + 1, hi)
    target_hi = min(max_r + 1, hi)
    if prev and prev["weight"] == w and sum(reps_top) < sum(prev["reps_at_top"]):
        reasons.append(f"Last time: {last_str} (fewer reps than the session before).")
        reasons.append(f"Keep {_fmt_w(w)} lb and win back those reps before adding weight.")
        action, headline = "HOLD", f"= {_fmt_w(w)} lb"
    else:
        reasons.append(f"Last time: {last_str}.")
        reasons.append(f"Keep {_fmt_w(w)} lb and add a rep per set. When all sets hit {hi}, add weight.")
        action, headline = "ADD_REPS", f"= {_fmt_w(w)} lb, +1 rep"
    return {
        "action": action,
        "headline": headline,
        "suggested_weight": w,
        "suggested_sets": n_sets,
        "suggested_reps": f"{target_lo}-{target_hi}" if target_lo != target_hi else f"{target_hi}",
        "reasons": reasons,
        "confidence": 0.85 if prev else 0.6,
        "history": hist,
    }


def generate_exercise_recommendation(db: Session, exercise: Exercise, before=None) -> Optional[Dict[str, Any]]:
    rows = history_sessions(db, exercise.id, before=before)
    if not rows:
        return None
    sessions = with_reps([_session_summary(se, when) for se, when in rows])
    long_rows = long_history_sessions(db, exercise.id, before=before)
    long_hist = [_session_summary(se, when) for se, when in long_rows]
    today = (before.date() if isinstance(before, datetime) else before) if before else date.today()
    suggestion = build_suggestion(sessions, weight_increment(exercise.name), today=today, long_history=long_hist,
                                  min_w=min_weight(exercise.name))
    latest = sessions[0]
    muscle_group = exercise.metadata_info.muscle_group if exercise.metadata_info else "Other"
    return {
        "exercise_id": exercise.id,
        "exercise_name": exercise.display_name,
        "raw_name": exercise.name,
        "muscle_group": muscle_group,
        "latest_performance": {
            "date": latest["date"],
            "weight_lb": latest["weight"],
            "weight_kg": latest["weight"],
            "reps": max(latest["reps_at_top"]) if latest["reps_at_top"] else 0,
            "sets": latest["working_sets"],
            "volume_lb": latest["volume"],
            "volume_kg": latest["volume"],
            "set_list": latest["sets"],
        },
        "previous_performance": sessions[1] if len(sessions) > 1 else None,
        **suggestion,
    }


def get_all_recommendations(db: Session) -> List[Dict[str, Any]]:
    recommendations = []
    for ex in db.query(Exercise).all():
        rec = generate_exercise_recommendation(db, ex)
        if rec:
            recommendations.append(rec)
    recommendations.sort(key=lambda r: (r["confidence"], r["exercise_name"]), reverse=True)
    return recommendations


# ------------------------------------------------------------------ set-by-set plan
def _reps_range(text: str) -> Tuple[int, int]:
    import re as _re

    nums = [int(n) for n in _re.findall(r"\d+", text or "")]
    if not nums:
        return (8, 10)
    return (min(nums), max(nums))


def build_set_plan(sug: Dict[str, Any], last: Dict[str, Any], workout_weight: float = 0.0) -> List[Dict[str, Any]]:
    """
    Today's target set by set: [{"weight": 140, "reps": 12}, {"weight": 140, "reps": 11}, ...].
    Keeps last time's structure: lighter back-off / drop sets stay as lighter sets, scaled to the new
    top weight. Adding reps -> +1 per set (capped); a new weight -> start at the top of the range and
    lose one rep per set, never below the bottom of the range.
    """
    if sug.get("action") == "SKIP":
        return []
    inc = sug.get("increment") or DEFAULT_INCREMENT_LB
    new_top = sug.get("suggested_weight") or 0.0
    if new_top <= 0 and workout_weight > 0:
        new_top = workout_weight
    last_sets = [s for s in (last.get("sets") or []) if s.get("reps", 0) > 0] or [
        {"weight": last.get("weight", 0.0), "reps": r} for r in (last.get("reps_at_top") or []) if r > 0
    ]
    top = last.get("weight") or 0.0
    n = max(int(sug.get("suggested_sets") or len(last_sets) or 3), 1)

    # structure: top sets then back-off sets (as share of the top weight), resized to n sets
    tops = [s for s in last_sets if not top or s["weight"] >= top - 0.01]
    backs = [s for s in last_sets if top and s["weight"] < top - 0.01]
    n_backs = min(len(backs), max(n - 1, 0))
    n_tops = n - n_backs
    lo, hi = _reps_range(sug.get("suggested_reps", ""))
    action = sug.get("action")

    def scaled(w: float) -> float:
        if not top or new_top <= 0:
            return new_top
        step = inc / 2.0
        val = round(new_top * (w / top) / step) * step
        floor = sug.get("min_weight") or 0.0
        return max(min(round(val, 1), new_top - step), floor, 0.0)

    weights = [new_top] * n_tops + [scaled(b["weight"]) for b in backs[:n_backs]]
    top_reps = [s["reps"] for s in tops][:n_tops]
    while len(top_reps) < n_tops:
        top_reps.append(top_reps[-1] if top_reps else hi)
    prev_reps = top_reps + [b["reps"] for b in backs[:n_backs]]

    same_weight = abs(new_top - top) < 0.01 or (top <= 0 and new_top <= 0)
    out = []
    for i in range(n):
        if same_weight and action == "ADD_REPS":
            reps = min(prev_reps[i] + 1, hi)
        elif same_weight and action in ("HOLD",) and prev_reps[i] > 0:
            reps = min(max(prev_reps[i], lo), hi)
        else:
            reps = max(lo, hi - i)
        out.append({"weight": weights[i], "reps": int(reps)})
    return out
