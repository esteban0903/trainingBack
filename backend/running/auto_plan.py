"""
Automatic running distances
===========================
Instead of copying distances from somebody else's plan, the week is built from what he really does:

1. WHAT HE CAN HANDLE: km of each of the last 4 weeks (7-day windows ending yesterday), the longest
   run of the last 4 weeks, and how many runs he finished.
2. HOW IT WENT: adherence (share of the planned distance he ran; a skipped session counts 0) and
   strain of the last 6 runs (hard = 1, moderate = 0.4, easy = 0; a run cut short already counts as hard).
3. THE WEEK'S KM, by mode:
     build    he finished what was planned and the runs were not hard  -> +7% (never more than +1.5 km,
              never more than 10% over his best recent week)
     hold     it went OK but not great                                 -> the same km
     deload   he cut sessions short, skipped them, or 2 of the last 3 were hard -> 80% of his usual week
     return   no runs in the last 7 days                               -> 65% (or 50%) of his usual week
4. THE SPLIT: long run (~42%), easy run (~31%), the middle day (~27%); no run above 110% of his longest
   recent one, none under 2 km.
5. THE TYPE: easy by default. A medium run (easy + a steady finish) only after 2 good weeks; intervals only
   when he is not rebuilding, 3 consecutive good weeks, low strain, 9+ km in the week; never two weeks in a row.
6. TODAY: if the watch says he is tired (sleep, HRV, legs yesterday, hard run yesterday), today's run is cut.

Sessions are stored in planned_runs flagged "auto": true; the watch, the targets (HR / pace) and the gym planner
use them exactly like pasted ones. Pasted sessions that auto replaced are kept so they can be restored.
"""

import json
import logging
import os
from datetime import date, datetime, time, timedelta
from statistics import mean, median
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session, selectinload

from ..database.memo import reads_once, setting
from ..database.models import Activity, AppMeta, PlannedRun, RunningActivity
from ..analytics.day_status import sick_days, status_on
from .effort import analyze_many, planned_meters
from .sessions import get_auto_send, remove_from_garmin, send_session
from .targets import _fatigue, get_pattern, runner_profile, zone
from .workout_text import Repeat, Session as RunSession, Step, Target, infer_kind, session_to_dict

logger = logging.getLogger("running.auto")

AUTO_KEY = "run_auto_plan"
BACKUP_KEY = "run_auto_replaced"
MIN_KM = 2.0
GROWTH = 0.07
MAX_STEP_UP_KM = 1.5
MAX_OVER_PEAK = 0.10
DELOAD = 0.80
SHARES = {"long": 0.42, "easy": 0.31, "intervals": 0.27, "tempo": 0.27, "recovery": 0.20}
STRAIN = {"hard": 1.0, "moderate": 0.4, "easy": 0.0}


# ------------------------------------------------------------------ settings
def get_enabled(db: Session) -> bool:
    row = setting(db, AUTO_KEY)
    return bool(row and row.value == "true")


def _set_meta(db: Session, key: str, value: str) -> None:
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=value))
    else:
        row.value = value


def _backup(db: Session) -> Dict[str, Any]:
    row = setting(db, BACKUP_KEY)
    try:
        return json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}


# ------------------------------------------------------------------ what he really did
def collect(db: Session, d0: date) -> Dict[str, Any]:
    """Runs of the 42 days before `d0`, the week windows, adherence and strain."""
    since = d0 - timedelta(days=42)
    acts = (
        db.query(Activity).options(selectinload(Activity.running))
        .filter(Activity.activity_type == "RUNNING",
                Activity.start_time_local >= datetime.combine(since, time.min),
                Activity.start_time_local < datetime.combine(d0, time.min))
        .order_by(Activity.start_time_local).all()
    )
    effort = analyze_many(db, acts)
    plans = {p.run_date: p for p in db.query(PlannedRun).filter(PlannedRun.run_date >= since, PlannedRun.run_date < d0)}

    def goal_km(day: date) -> Optional[float]:
        p = plans.get(day)
        meters = planned_meters(json.loads(p.workout_json)) if p and p.workout_json else None
        return meters / 1000 if meters else None

    runs: List[Dict[str, Any]] = []
    for a in acts:
        meters = (a.running.distance_meters if a.running else None) or 0
        if meters < 500:
            continue
        day = a.start_time_local.date()
        runs.append({"date": day, "km": meters / 1000, "effort": effort[a.id]["effort"], "goal": goal_km(day)})
    sick = set(sick_days(db))
    done = {r["date"] for r in runs} | sick  # sick is not skipping
    for day in plans:  # planned and not done: he skipped it
        if day not in done and goal_km(day):
            runs.append({"date": day, "km": 0.0, "effort": None, "goal": goal_km(day), "skipped": True})
    runs.sort(key=lambda r: r["date"])

    weeks = []
    for i in range(1, 5):
        start = d0 - timedelta(days=7 * i)
        sel = [r for r in runs if start <= r["date"] <= start + timedelta(days=6) and r["km"] > 0]
        weeks.append({"start": start.isoformat(), "km": round(sum(r["km"] for r in sel), 1), "runs": len(sel)})

    with_goal = [r for r in runs if r["goal"] and r["date"] not in sick][-6:]
    adherence = mean(min(r["km"] / r["goal"], 1.0) for r in with_goal) if len(with_goal) >= 2 else None
    finished = [r for r in runs if r["km"] > 0][-6:]
    strain = mean(STRAIN.get(r["effort"], 0.0) for r in finished) if len(finished) >= 3 else None
    last3 = [r for r in runs if r["km"] > 0][-3:]
    longest = max((r["km"] for r in runs if r["km"] > 0 and r["date"] >= d0 - timedelta(days=28)), default=0.0)
    active = [w for w in weeks if w["runs"]]
    last_run = max((r["date"] for r in runs if r["km"] > 0), default=None)
    return {
        "weeks": weeks,
        "chronic": round(mean(w["km"] for w in active), 1) if active else 0.0,
        "peak": max((w["km"] for w in weeks), default=0.0),
        "adherence": round(adherence, 2) if adherence is not None else None,
        "strain": round(strain, 2) if strain is not None else None,
        "hard_of_last3": sum(1 for r in last3 if r["effort"] == "hard"),
        "longest_28d": round(longest, 1),
        "n_runs": len([r for r in runs if r["km"] > 0]),
        "good_weeks": sum(1 for w in weeks[:3] if w["runs"] >= 2),
        "days_since_run": (d0 - last_run).days if last_run else None,
        "recent_quality": any(p.title and (p.title.startswith("Series") or p.title.startswith("Carrera Media"))
                              for d, p in plans.items() if d >= d0 - timedelta(days=7)),
        "recent_intervals": any(p.kind == "intervals" for d, p in plans.items() if d >= d0 - timedelta(days=7)),
    }


# ------------------------------------------------------------------ how many km this week
def decide(st: Dict[str, Any]) -> Tuple[str, float, List[str]]:
    """(mode, km for the week, reasons)."""
    last, peak, chronic = st["weeks"][0]["km"], st["peak"], st["chronic"]
    adh, strain = st["adherence"], st["strain"]
    if st["n_runs"] < 3:
        return "start", 8.0, ["Not much running history yet: a gentle first week (about 8 km)."]
    if last == 0:
        factor = 0.65 if (st["days_since_run"] or 0) < 14 else 0.5
        return "return", chronic * factor, [
            f"No runs in the last 7 days: coming back at {factor:.0%} of your usual week ({chronic:.1f} km)."]
    cut = adh is not None and adh < 0.8
    tired = st["hard_of_last3"] >= 2 and (strain or 0) > 0.5
    if cut or tired:
        why = []
        if cut:
            why.append(f"You finished {adh:.0%} of the distance planned lately.")
        if tired:
            why.append(f"{st['hard_of_last3']} of your last 3 runs came out hard.")
        usual = max(last, chronic)  # a week short because he skipped runs must not drag the plan down
        floor = max(0.6 * peak, 3 * MIN_KM)
        return "deload", max(usual * DELOAD, floor), why + [
            f"Lighter week: {DELOAD:.0%} of your usual week ({usual:.1f} km). If easy runs keep coming out hard, "
            "slow the pace as well as the distance."]
    good = (adh is None or adh >= 0.93) and (strain is None or strain <= 0.35)
    if good:
        grow = min(last * (1 + GROWTH), last + MAX_STEP_UP_KM)
        if last < 0.85 * peak:  # coming back up after a lighter week: climb faster, up to ~95% of the peak
            grow = min(last * 1.15, peak * 0.95)
        km = min(grow, max(peak, last) * (1 + MAX_OVER_PEAK))
        return "build", max(km, last), [
            "You finished what was planned and the runs were not hard: "
            f"+{(km / last - 1) * 100:.0f}% over last week ({last:.1f} km)."]
    return "hold", last, [f"It went OK but not great (adherence {adh:.0%}, strain {strain:.0%}): same km as last week."
                          if adh is not None and strain is not None else "Same km as last week."]


# ------------------------------------------------------------------ split between days
def split(week_km: float, roles: List[str], cap: float) -> List[float]:
    """Km per day by role, none above `cap`, none under 2 km (the smallest role is dropped, returned as 0)."""
    roles = list(roles)
    out = [0.0] * len(roles)
    live = list(range(len(roles)))
    while live:
        total_w = sum(SHARES.get(roles[i], 0.3) for i in live)
        want = {i: week_km * SHARES.get(roles[i], 0.3) / total_w for i in live}
        if min(want.values()) >= MIN_KM or len(live) == 1:
            break
        live.remove(min(live, key=lambda i: want[i]))
    left = week_km
    free = list(live)
    for _ in range(3):  # clip at the cap and share what is left among the others
        total_w = sum(SHARES.get(roles[i], 0.3) for i in free) or 1
        clipped = [i for i in free if left * SHARES.get(roles[i], 0.3) / total_w > cap]
        if not clipped:
            break
        for i in clipped:
            out[i] = cap
            left -= cap
            free.remove(i)
    total_w = sum(SHARES.get(roles[i], 0.3) for i in free) or 1
    for i in free:
        out[i] = min(cap, left * SHARES.get(roles[i], 0.3) / total_w)
    return [round(max(x, 0.0), 1) if x >= MIN_KM else 0.0 for x in out]


# ------------------------------------------------------------------ sessions
def _warm(meters: float) -> float:
    return 1000.0 if meters >= 3000 else 500.0


def build_easy(meters: float, day: date, title: str) -> RunSession:
    warm = _warm(meters)
    return RunSession(day, title, [Step("warmup", "distance", warm), Step("interval", "distance", meters - warm)])


def build_medium(meters: float, day: date, profile: Optional[Dict[str, Any]]) -> RunSession:
    warm, cool = _warm(meters), (500.0 if meters >= 4000 else 0.0)
    steady = min(max(round(meters * 0.3, -2), 1000.0), 2500.0)
    easy = meters - warm - cool - steady
    hr = zone(profile, "medium") if profile else None
    steady_step = Step("interval", "distance", steady, [Target("hr", low=hr[0], high=hr[1])] if hr else [],
                       note="Steady: a bit faster than easy, still able to talk")
    steps: List[Any] = [Step("warmup", "distance", warm)]
    if easy >= 300:
        steps.append(Step("interval", "distance", easy))
    steps.append(steady_step)
    if cool:
        steps.append(Step("cooldown", "distance", cool))
    return RunSession(day, "Carrera Media", steps)


def build_intervals(meters: float, day: date) -> Optional[RunSession]:
    n = max(3, min(8, int((meters - 1500) // 600)))
    cool = meters - 1000 - n * 600
    if cool < 300:
        return None
    return RunSession(day, f"Series {n}x400 m", [
        Step("warmup", "distance", 1000.0),
        Repeat(n, [Step("interval", "distance", 400.0), Step("recovery", "distance", 200.0)]),
        Step("cooldown", "distance", float(cool))])


def _quality_ok(st: Dict[str, Any], mode: str, week_km: float, profile: Dict[str, Any]) -> Tuple[bool, bool]:
    """(medium run allowed, intervals allowed)."""
    adh, strain = st["adherence"], st["strain"]
    steady = mode in ("build", "hold") and (adh is None or adh >= 0.85) and (strain is None or strain <= 0.5)
    medium = steady and week_km >= 7.5 and st["good_weeks"] >= 2
    intervals = (medium and not profile.get("rebuilding") and st["good_weeks"] >= 3 and week_km >= 9
                 and (adh is None or adh >= 0.9) and (strain is None or strain <= 0.35) and not st["recent_intervals"])
    return medium, intervals


# ------------------------------------------------------------------ the plan
def _late() -> bool:
    """After 3 pm local time today's run is not going to happen: the plan starts tomorrow."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(os.getenv("APP_TZ", "America/Bogota"))).hour >= 15
    except Exception:
        return False


@reads_once
def build_plan(db: Session, today: date, late: Optional[bool] = None) -> Dict[str, Any]:
    """Sessions for the next 7 days from his own data (nothing is saved)."""
    done_today = db.query(Activity.id).filter(
        Activity.activity_type == "RUNNING",
        Activity.start_time_local >= datetime.combine(today, time.min),
        Activity.start_time_local < datetime.combine(today + timedelta(days=1), time.min)).first()
    sick_today = status_on(db, today) == "sick"
    d0 = today + timedelta(days=1) if (done_today or sick_today or (_late() if late is None else late)) else today
    st = collect(db, d0)
    profile = runner_profile(db, min(d0, today))
    mode, week_km, reasons = decide(st)
    if any((today - d).days in (0, 1, 2) for d in sick_days(db)) and mode not in ("return", "start"):
        mode, week_km = "deload", min(week_km, max(st["chronic"] * DELOAD, 2 * MIN_KM))
        reasons = ["You were sick: an easier week to come back."] + [r for r in reasons if not r.startswith("Lighter week")]
    week_km = round(week_km, 1)

    pattern = get_pattern(db)
    days = [d0 + timedelta(days=i) for i in range(7) if (d0 + timedelta(days=i)).weekday() in pattern]
    roles = [pattern[d.weekday()] for d in days]
    medium_ok, intervals_ok = _quality_ok(st, mode, week_km, profile)
    cap = max(st["longest_28d"] * (1 + MAX_OVER_PEAK), 3.0)
    kms = split(week_km, roles, cap)

    fat, fat_why = (0, [])
    if days and days[0] == today:
        try:
            fat, fat_why = _fatigue(db, today, profile)
        except Exception as e:  # tiredness data is a help, never a reason to fail
            logger.info(f"No fatigue data: {e}")

    sessions: List[Dict[str, Any]] = []
    quality_used = False
    for day, role, km in zip(days, roles, kms):
        if km <= 0:
            continue
        why: List[str] = [f"{SHARES.get(role, 0.3):.0%} of the {week_km:.1f} km week"]
        if day == today and fat >= 1:
            km = round(km * (0.75 if fat >= 2 else 0.9), 1)
            why.append(f"Cut for today's tiredness ({', '.join(fat_why)})")
            if km < MIN_KM:
                continue
        meters = round(km * 1000, -2)
        role_run = "easy"
        sess: Optional[RunSession] = None
        if role in ("intervals", "tempo") and not quality_used and not (day == today and fat >= 2):
            if intervals_ok and meters >= 3500:
                sess = build_intervals(meters, day)
                role_run = "intervals"
                why.append("Short intervals: you have 3 good weeks in a row and the runs have been easy for you")
            if sess is None and medium_ok:
                sess = build_medium(meters, day, profile)
                role_run = "medium"
                why.append("Medium run: easy running with a steady finish; the base is solid enough")
            quality_used = sess is not None
        if sess is None:
            title = "Carrera Larga" if role == "long" else "Carrera Suave"
            sess = build_easy(meters, day, title)
            if role in ("intervals", "tempo"):
                why.append("Kept easy: the base is not ready for faster work yet")
        d = session_to_dict(sess)
        if role_run == "intervals":
            d["kind"] = "intervals"
        sessions.append({**{k: d[k] for k in ("date", "title", "kind", "steps", "distance_km", "estimated_minutes")},
                         "auto": True, "role": role_run if role_run != "easy" else ("long" if role == "long" else "easy"), "why": why})

    return {
        "from": d0.isoformat(), "mode": mode, "week_km": round(sum(s["distance_km"] for s in sessions), 1),
        "target_km": week_km, "reasons": reasons, "sessions": sessions,
        "stats": {k: st[k] for k in ("weeks", "chronic", "peak", "adherence", "strain", "longest_28d", "good_weeks")},
        "rebuilding": bool(profile.get("rebuilding")),
    }


# ------------------------------------------------------------------ saving
def apply_plan(db: Session, client, today: date, plan: Dict[str, Any]) -> Dict[str, Any]:
    """
    Stores the sessions in planned_runs. Days of the horizon that had a pasted session keep a copy of it
    (restore_manual brings it back); old auto sessions that no longer apply are removed.
    """
    d0 = date.fromisoformat(plan["from"])
    horizon = {d0 + timedelta(days=i) for i in range(7)}
    backup = _backup(db)
    wanted = {s["date"]: s for s in plan["sessions"]}
    changed, resent = [], []

    for row in db.query(PlannedRun).filter(PlannedRun.run_date >= d0, PlannedRun.run_date <= d0 + timedelta(days=6)).all():
        stored = json.loads(row.workout_json) if row.workout_json else None
        if row.run_date.isoformat() in wanted:
            continue
        if stored and stored.get("auto"):  # an old auto session that no longer fits
            remove_from_garmin(client, row.garmin_workout_id, row.garmin_schedule_id)
            db.delete(row)
            changed.append(row.run_date.isoformat())

    for iso, s in wanted.items():
        day = date.fromisoformat(iso)
        row = db.query(PlannedRun).filter(PlannedRun.run_date == day).first()
        if row is None:
            row = PlannedRun(run_date=day)
            db.add(row)
        elif row.workout_json:
            old = json.loads(row.workout_json)
            if not old.get("auto") and iso not in backup:
                backup[iso] = {"kind": row.kind, "title": row.title, "note": row.note, "workout_json": row.workout_json}
            if old.get("auto") and old.get("steps") == s["steps"] and old.get("title") == s["title"]:
                row.workout_json = json.dumps(s, ensure_ascii=False)  # same session: only the reasons may change
                continue
        was_on_watch = bool(row.garmin_workout_id and row.sent_at)
        row.kind, row.title, row.note = s["kind"], s["title"], s["title"]
        row.workout_json = json.dumps(s, ensure_ascii=False)
        row.sent_at, row.send_error = None, None
        changed.append(iso)
        if client is not None and (was_on_watch or get_auto_send(db)):
            db.commit()
            send_session(db, client, day)
            resent.append(iso)
    _set_meta(db, BACKUP_KEY, json.dumps(backup))
    db.commit()
    return {"changed": changed, "sent": resent}


def restore_manual(db: Session, client, today: date) -> Dict[str, Any]:
    """Auto off: future auto sessions go away and the pasted ones they replaced come back."""
    backup = _backup(db)
    restored, removed = [], []
    for row in db.query(PlannedRun).filter(PlannedRun.run_date >= today).all():
        stored = json.loads(row.workout_json) if row.workout_json else None
        if not (stored and stored.get("auto")):
            continue
        iso = row.run_date.isoformat()
        if iso in backup:
            b = backup.pop(iso)
            row.kind, row.title, row.note, row.workout_json = b["kind"], b["title"], b["note"], b["workout_json"]
            row.sent_at, row.send_error = None, None
            restored.append(iso)
        else:
            remove_from_garmin(client, row.garmin_workout_id, row.garmin_schedule_id)
            db.delete(row)
            removed.append(iso)
    _set_meta(db, BACKUP_KEY, json.dumps({k: v for k, v in backup.items() if k >= today.isoformat()}))
    db.commit()
    return {"restored": restored, "removed": removed}


def set_enabled(db: Session, client, today: date, value: bool) -> Dict[str, Any]:
    _set_meta(db, AUTO_KEY, "true" if value else "false")
    db.commit()
    if value:
        plan = build_plan(db, today)
        return {"enabled": True, "plan": plan, **apply_plan(db, client, today, plan)}
    return {"enabled": False, **restore_manual(db, client, today)}


def refresh(db: Session, client, today: date) -> Optional[Dict[str, Any]]:
    """Morning job: recompute with the latest runs and recovery data. None when auto is off."""
    if not get_enabled(db):
        return None
    plan = build_plan(db, today)
    return {"mode": plan["mode"], "week_km": plan["week_km"], **apply_plan(db, client, today, plan)}
