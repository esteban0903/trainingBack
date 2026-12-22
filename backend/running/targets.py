"""
Heart-rate and pace targets for each run
========================================
While he plans his own runs (switch in Settings; off when a coach writes them),
every planned run gets an HR range and/or a pace range built from his data:

* HR zones from his lactate threshold (measured by the watch, refreshed every morning).
  Without it: heart-rate reserve (Karvonen), max HR from his runs and resting HR.
* A reality check: easy never asks for less than the heart rate he actually runs at when
  he goes easy. A zone he can only reach by walking is not a running zone.
* Pace from HIS pace-vs-HR relationship: a line fitted on the km splits of the
  last weeks (pace at the HR range ends), so easy really means easy for him today.
* The run type comes from the pasted session (intervals, tempo, long...) or from
  his weekly pattern (default: Tuesday easy, Thursday intervals, Sunday long).
* Coming back (few runs, or a long break lately): intervals become easy running
  with short strides and long runs stay easy, until the base is back.
* Fatigue the same day (sleep, HRV, Body Battery, resting HR, Training Readiness,
  legs trained yesterday, a hard run yesterday): hard sessions turn easy and the
  HR ceiling drops a little.
"""

import json
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..database.memo import memoized, reads_once, setting
from ..analytics.day_status import status_on
from ..database.models import AppMeta, PlannedRun

ENABLED_KEY = "run_targets_enabled"
PATTERN_KEY = "run_week_pattern"
DEFAULT_PATTERN: Dict[int, str] = {1: "easy", 3: "intervals", 6: "long"}  # Tue, Thu, Sun
RUN_TYPES = ("easy", "long", "tempo", "intervals", "recovery")
ASSUMED_REST_HR = 55

# share of the heart-rate reserve (Karvonen) per type
HRR = {
    "recovery": (0.50, 0.62),
    "easy": (0.60, 0.72),
    "long": (0.58, 0.70),
    "tempo": (0.78, 0.86),
    "intervals": (0.86, 0.94),  # the fast reps
    "strides": (0.72, 0.80),    # coming back: short relaxed pick-ups
    "medium": (0.74, 0.82),     # steady finish, still able to talk
}
# share of the lactate threshold heart rate, used when the watch has measured it
LTHR = {
    "recovery": (0.75, 0.83),
    "easy": (0.78, 0.87),
    "long": (0.78, 0.87),
    "medium": (0.87, 0.93),
    "tempo": (0.94, 0.99),
    "intervals": (0.97, 1.03),
    "strides": (0.88, 0.95),
}
THRESHOLD_KEY = "lactate_threshold_hr"
EASY_TYPES = ("recovery", "easy", "long")
MIN_WIDTH = 12  # bpm: a narrower range beeps all the time
LABELS = {"easy": "Easy run", "long": "Long run", "tempo": "Tempo", "intervals": "Intervals", "recovery": "Recovery run",
          "race": "Race"}


# ------------------------------------------------------------------ settings
def get_enabled(db: Session) -> bool:
    row = setting(db, ENABLED_KEY)
    return row is None or row.value != "false"  # on by default


def get_pattern(db: Session) -> Dict[int, str]:
    row = setting(db, PATTERN_KEY)
    try:
        raw = json.loads(row.value) if row and row.value else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return dict(DEFAULT_PATTERN)
    return {int(k): v for k, v in raw.items() if str(k).isdigit() and 0 <= int(k) <= 6 and v in RUN_TYPES}


def set_settings(db: Session, enabled: Optional[bool] = None, pattern: Optional[Dict[int, Optional[str]]] = None) -> None:
    def put(key: str, value: str) -> None:
        row = db.get(AppMeta, key)
        if row is None:
            db.add(AppMeta(key=key, value=value))
        else:
            row.value = value
    if enabled is not None:
        put(ENABLED_KEY, "true" if enabled else "false")
    if pattern is not None:
        clean = {}
        for k, v in pattern.items():
            k = int(k)
            if not 0 <= k <= 6:
                raise ValueError("Weekdays go from 0 (Monday) to 6 (Sunday)")
            if v is None or v == "":
                continue
            if v not in RUN_TYPES:
                raise ValueError(f"Unknown run type '{v}'")
            clean[str(k)] = v
        put(PATTERN_KEY, json.dumps(clean))


# ------------------------------------------------------------------ his data
def _fmt_pace(s: Optional[float]) -> Optional[str]:
    if not s:
        return None
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def threshold_hr(db: Session) -> Optional[float]:
    row = setting(db, THRESHOLD_KEY)
    try:
        v = float(json.loads(row.value)["hr"]) if row and row.value else None
    except (ValueError, KeyError, TypeError):
        return None
    return v if v and 120 <= v <= 210 else None


def sync_threshold(db: Session, client) -> Optional[int]:
    """Lactate threshold HR the watch detected (it changes as he gets fitter)."""
    data = (client.get_lactate_threshold() or {}).get("speed_and_heart_rate") or {}
    hr = data.get("heartRate")
    if not hr or not 120 <= float(hr) <= 210:
        return None
    value = json.dumps({"hr": int(hr), "measured": str(data.get("calendarDate") or "")[:10]})
    row = db.get(AppMeta, THRESHOLD_KEY)
    if row is None:
        db.add(AppMeta(key=THRESHOLD_KEY, value=value))
    else:
        row.value = value
    db.commit()
    return int(hr)


def easy_floor(runs: List[Any], end: datetime) -> Optional[int]:
    """
    The lowest heart rate he really holds while running: the low end (20%) of the average HR of his
    calmest half of km splits in the last 6 weeks.
    """
    hrs = sorted(
        s.average_hr for a in runs if a.running and a.start_time_local >= end - timedelta(days=42)
        for s in (a.running.splits or [])
        if s.average_hr and (s.distance_meters or 0) >= 400 and s.pace_sec_km and s.pace_sec_km <= 600
    )
    if len(hrs) < 10:
        return None
    calm = hrs[: len(hrs) // 2]
    return int(calm[int(len(calm) * 0.2)])


def fit_pace_hr(points: List[Tuple[float, float]]) -> Optional[Dict[str, float]]:
    """Least squares pace = a + b * hr over (hr, pace) points. None if the relation isn't there."""
    if len(points) < 12:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0.0
    if b >= 0 or r2 < 0.15:  # pace must get faster as HR goes up
        return None
    return {"a": a, "b": b, "r2": round(r2, 2), "n": len(points)}


def runner_profile(db: Session, day: date) -> Dict[str, Any]:
    """Max/resting HR, the pace-HR line, usual and fastest split paces, and whether he is rebuilding."""
    from ..garmin.wellness import wellness_context
    from .effort import load_history, weekly_load_from_history

    end = datetime.combine(day, datetime.min.time())
    hist = load_history(db, end)
    runs = sorted(hist.runs, key=lambda a: a.start_time_local)
    w = wellness_context(db, day) or {}
    rest = (w.get("baseline") or {}).get("resting_hr") or w.get("resting_hr_7d") or w.get("resting_hr") or ASSUMED_REST_HR
    hr_max = hist.hr_max

    def split_points(since_days: int) -> List[Tuple[float, float]]:
        pts = []
        for a in runs:
            if a.start_time_local < end - timedelta(days=since_days) or not a.running:
                continue
            for s in a.running.splits or []:
                if s.average_hr and s.pace_sec_km and 200 <= s.pace_sec_km <= 660 and (s.distance_meters or 0) >= 400:
                    pts.append((float(s.average_hr), float(s.pace_sec_km)))
        return pts

    pts = split_points(42)
    if len(pts) < 12:
        pts = split_points(90)
    fit = fit_pace_hr(pts)
    paces = sorted(p for _, p in pts)
    recent = [a for a in runs if a.start_time_local >= end - timedelta(days=28)]
    gaps = [(b.start_time_local - a.start_time_local).days for a, b in zip(runs, runs[1:])
            if b.start_time_local >= end - timedelta(days=42)]
    weekly = weekly_load_from_history(hist, day)
    rebuilding = len(recent) < 8 or any(g >= 21 for g in gaps) or (bool(runs) and (end - runs[0].start_time_local).days < 42)
    return {
        "hr_max": float(hr_max) if hr_max else None,
        "hr_rest": float(rest),
        "threshold": threshold_hr(db),
        "easy_floor": easy_floor(runs, end),
        "fit": fit,
        "usual_pace": median(paces) if paces else None,
        "fast_pace": paces[max(0, int(len(paces) * 0.10) - 1)] if len(paces) >= 10 else None,
        "runs_last_28d": len(recent),
        "rebuilding": rebuilding,
        "weekly": weekly,
        "wellness": w or None,
    }


def _hr(profile: Dict[str, Any], lo: float, hi: float) -> Optional[Tuple[int, int]]:
    mx, rest = profile["hr_max"], profile["hr_rest"]
    if not mx or mx <= rest + 30:
        return None
    return int(round(rest + lo * (mx - rest))), int(round(rest + hi * (mx - rest)))


def zone(profile: Dict[str, Any], kind: str, down: float = 0.0, cap: float = 0.0) -> Optional[Tuple[int, int]]:
    """HR range for a kind of running; `down`/`cap` lower its ends when he is tired."""
    lt = profile.get("threshold")
    if lt:
        lo, hi = LTHR[kind]
        r = int(round((lo - down) * lt)), int(round((hi - cap) * lt))
    else:
        lo, hi = HRR[kind]
        r = _hr(profile, lo - down, hi - cap)
    floor = profile.get("easy_floor")
    if r and floor and kind in EASY_TYPES and r[0] < floor:
        # tired or not, he has to be able to run it: the floor moves up, the ceiling only if there is no room
        r = floor, max(r[1], floor + MIN_WIDTH)
    return r


def _pace_at(profile: Dict[str, Any], hr: float) -> Optional[float]:
    f = profile["fit"]
    return f["a"] + f["b"] * hr if f else None


# ------------------------------------------------------------------ the target for one day
@memoized
def _planned_rows(db: Session) -> Dict[date, PlannedRun]:
    return {p.run_date: p for p in db.query(PlannedRun).filter(PlannedRun.run_date >= date.today() - timedelta(days=60))}


def _is_auto(planned: PlannedRun) -> bool:
    try:
        return bool(json.loads(planned.workout_json or "{}").get("auto"))
    except ValueError:
        return False


def _base_type(planned: Optional[PlannedRun], pattern: Dict[int, str], day: date) -> Optional[str]:
    kind = planned.kind if planned else None
    if kind in ("intervals", "tempo", "long", "race"):
        return kind
    if planned and _is_auto(planned):  # chosen by the automatic plan: easy on purpose, whatever the weekday
        return kind or "easy"
    if day.weekday() in pattern:
        return pattern[day.weekday()]
    return kind or None


def _fatigue(db: Session, day: date, profile: Dict[str, Any]) -> Tuple[int, List[str]]:
    from ..analytics.plan import _gym_groups_by_day
    from ..analytics.run_plan import _wellness_points, get_runs

    from ..garmin.wellness import wellness_context

    pts, notes = _wellness_points(wellness_context(db, day))  # only exists for today / yesterday
    yesterday = day - timedelta(days=1)
    ahead = yesterday > date.today()  # nothing recorded yet for the day before: no queries
    legs = set() if ahead else _gym_groups_by_day(db, yesterday, day).get(yesterday, set())
    if "Legs" in legs:
        pts += 1
        notes.append("legs trained yesterday")
    prev = None if ahead else get_runs(db, yesterday, yesterday, day).get(yesterday)
    if prev and prev.get("source") == "done" and prev.get("effort") == "hard":
        pts += 1
        notes.append("hard run yesterday")
    wk = profile.get("weekly") or {}
    # while rebuilding, every week is "more than usual": the ratio says nothing about fatigue then
    if wk.get("ratio") and wk["ratio"] >= 1.5 and not profile.get("rebuilding"):
        pts += 1
        notes.append(f"running load {wk['ratio']:.1f}x your usual week")
    return max(pts, 0), notes


@reads_once
def run_targets(db: Session, day: date, profile: Optional[Dict[str, Any]] = None,
                today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Targets for the run planned (or usual in his pattern) on `day`; None if there is no run."""
    planned = _planned_rows(db).get(day)
    if status_on(db, day) == "sick":
        return None
    base = _base_type(planned, get_pattern(db), day)
    if base is None:
        return None
    profile = profile or runner_profile(db, min(day, today or date.today()))  # his data as of today
    notes: List[str] = []
    run_type = base
    if base == "race":
        return {"date": day.isoformat(), "type": "race", "label": LABELS["race"], "base_type": base,
                "notes": ["Race: run by feel / your race plan."], "planned_title": planned.title if planned else None,
                "from_pattern": False, "mode": "none"}

    if profile["rebuilding"] and base in ("intervals", "tempo", "long"):
        notes.append("You're building your running base back: "
                     + {"intervals": "easy run with 4-6 relaxed 20 s pick-ups instead of intervals.",
                        "tempo": "steady easy running instead of tempo.",
                        "long": "the long run stays at easy effort; only the distance grows."}[base])
        run_type = "easy" if base != "long" else "long"
        strides = base == "intervals"
    else:
        strides = False

    fat, why = _fatigue(db, day, profile)
    cap = 0.0
    if fat >= 2 and run_type in ("intervals", "tempo"):
        notes.append(f"Tired today ({', '.join(why)}): easy run instead, the hard session can move to another day.")
        run_type, strides = "easy", False
    elif fat >= 1 and why:
        notes.append(f"Some fatigue ({', '.join(why)}): keep the heart rate at the low end.")
    if fat >= 1:
        cap = 0.03 if fat == 1 else 0.05

    # on interval days the "steady" range is for the easy parts; the fast reps get their own (work)
    hr = zone(profile, "easy" if run_type == "intervals" else run_type,
              down=cap / 2 if run_type in EASY_TYPES else 0.0, cap=cap)
    out: Dict[str, Any] = {
        "date": day.isoformat(),
        "weekday": day.strftime("%A"),
        "type": run_type,
        "label": LABELS.get(run_type, run_type),
        "base_type": base,
        "from_pattern": not (planned and planned.kind == base),
        "planned_title": planned.title if planned else None,
        "notes": notes,
        "hr": {"low": hr[0], "high": hr[1]} if hr else None,
        "pace": None,
        "work": None,
        "recovery": None,
        "strides": strides,
    }
    # pace for the steady part: from his pace-HR line at the HR range ends, else around his usual pace
    if hr and profile["fit"]:
        fast, slow = _pace_at(profile, hr[1]), _pace_at(profile, hr[0])
        if profile["usual_pace"]:
            fast = max(fast, profile["usual_pace"] - 75)
            slow = min(slow, profile["usual_pace"] + 90)
        if run_type == "long":
            fast, slow = fast + 10, slow + 10
        if slow - fast < 15:
            mid = (slow + fast) / 2
            fast, slow = mid - 8, mid + 8
        out["pace"] = {"fast": round(fast), "slow": round(slow)}
    elif profile["usual_pace"] and run_type in ("easy", "long", "recovery"):
        u = profile["usual_pace"] + (15 if run_type != "easy" else 0) + (10 if fat else 0)
        out["pace"] = {"fast": round(u - 10), "slow": round(u + 20)}

    eh = zone(profile, "easy")
    out["easy_hr"] = {"low": eh[0], "high": eh[1]} if eh else None  # warm-up / cool-down
    if run_type == "intervals":
        whr = zone(profile, "intervals")
        rhr = zone(profile, "recovery")
        wp = None
        if profile["fast_pace"]:
            wp = {"fast": round(profile["fast_pace"] - 10), "slow": round(profile["fast_pace"] + 5)}
        elif whr and profile["fit"]:
            wp = {"fast": round(_pace_at(profile, whr[1])), "slow": round(_pace_at(profile, whr[0]))}
        out["work"] = {"pace": wp, "hr": {"low": whr[0], "high": whr[1]} if whr else None}
        out["recovery"] = {"hr": {"low": rhr[0], "high": rhr[1]} if rhr else None}
    if strides:
        s = zone(profile, "strides")
        out["strides_hr"] = {"low": s[0], "high": s[1]} if s else None

    good_fit = bool(profile["fit"] and profile["fit"]["r2"] >= 0.3)
    out["mode"] = "both" if (out["hr"] and out["pace"] and good_fit) else "hr" if out["hr"] else "pace" if out["pace"] else "none"
    out["summary"] = summary(out)
    out["data"] = {
        "hr_max": profile["hr_max"], "hr_rest": profile["hr_rest"], "runs_last_28d": profile["runs_last_28d"],
        "threshold": profile.get("threshold"), "easy_floor": profile.get("easy_floor"),
        "rebuilding": profile["rebuilding"], "pace_hr_fit": profile["fit"]["r2"] if profile["fit"] else None,
    }
    return out


def summary(t: Dict[str, Any]) -> str:
    """One line: 'Easy run · 138-151 bpm · 7:05-7:35/km'."""
    parts = [t["label"]]
    w = t.get("work") or {}
    if w.get("pace") or w.get("hr"):
        fast = (f"{_fmt_pace(w['pace']['fast'])}-{_fmt_pace(w['pace']['slow'])}/km" if w.get("pace")
                else f"{w['hr']['low']}-{w['hr']['high']} bpm")
        parts.append(f"fast reps {fast}")
        if t.get("hr"):
            parts.append(f"easy parts {t['hr']['low']}-{t['hr']['high']} bpm")
        return " · ".join(parts)
    if t.get("hr") and t["mode"] in ("hr", "both"):
        parts.append(f"{t['hr']['low']}-{t['hr']['high']} bpm")
    if t.get("pace") and t["mode"] in ("pace", "both"):
        parts.append(f"{_fmt_pace(t['pace']['fast'])}-{_fmt_pace(t['pace']['slow'])}/km")
    if t.get("strides"):
        parts.append("+ 4-6 × 20 s strides")
    return " · ".join(parts)


@reads_once
def targets_between(db: Session, start: date, end: date) -> List[Dict[str, Any]]:
    if not get_enabled(db):
        return []
    out, profile, d = [], None, start
    while d <= end:
        if profile is None:
            profile = runner_profile(db, min(d, date.today()))
        t = run_targets(db, d, profile)
        if t:
            out.append(t)
        d += timedelta(days=1)
    return out


# ------------------------------------------------------------------ into the watch workout
def apply_to_session(session, t: Dict[str, Any]) -> int:
    """
    Fills the targets of the steps that have none (steps with targets written by him or a coach
    are never touched). Returns how many steps got a target.
    """
    from .workout_text import Repeat, Target

    def hr_t(r: Optional[Dict[str, int]]):
        return Target("hr", low=r["low"], high=r["high"]) if r else None

    def pace_t(r: Optional[Dict[str, int]]):
        return Target("pace", low=r["fast"], high=r["slow"]) if r else None

    filled = [0]
    steady = []
    if t.get("mode") in ("hr", "both"):
        steady.append(hr_t(t.get("hr")))
    if t.get("mode") in ("pace", "both"):
        steady.append(pace_t(t.get("pace")))
    steady = [x for x in steady if x]
    work = t.get("work") or {}
    work_targets = [x for x in (pace_t(work.get("pace")), hr_t(work.get("hr"))) if x] if work else []
    if t.get("strides"):
        work_targets = [x for x in (hr_t(t.get("strides_hr")),) if x]
    rec = [x for x in (hr_t((t.get("recovery") or {}).get("hr")) or hr_t(t.get("easy_hr")),) if x]
    easy = [x for x in (hr_t(t.get("easy_hr")),) if x]

    def walk(nodes, in_repeat: bool):
        for n in nodes:
            if isinstance(n, Repeat):
                walk(n.steps, True)
                continue
            if n.targets:
                continue
            if n.type in ("warmup", "cooldown"):
                new = easy
            elif n.type == "recovery":
                new = rec
            elif n.type == "interval":
                new = work_targets if (in_repeat and work_targets) else steady
            else:
                new = []
            if new:
                n.targets = list(new[:2])
                filled[0] += 1

    walk(session.steps, False)
    return filled[0]
