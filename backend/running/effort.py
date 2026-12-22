"""
How hard was a run, for THIS runner
===================================
Every finished run is compared with the runner's own last ~4 months:

* Garmin's personal metrics when available: Training Effect (aerobic /
  anaerobic), training load and its "main benefit" label, time in HR zones,
  and the RPE / feel entered on the watch.
* Otherwise heart rate vs the runner's max and usual HR, a TRIMP-style load
  (duration x HR intensity) ranked against their history, pace vs their usual
  pace, and the lap structure (fast/slow alternation = intervals).

Result: effort (easy / moderate / hard), type (easy run / intervals / tempo /
long / race), the reasons in plain words, and how it affects the gym.
"""

import json
import math
from bisect import bisect_left
from datetime import date, datetime, timedelta  # noqa: F401
from statistics import median, pstdev
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session, joinedload

from ..database.memo import memoized
from ..database.models import Activity, PlannedRun, RunningActivity

HISTORY_DAYS = 120
MIN_HISTORY = 5
ASSUMED_REST_HR = 55

TYPE_LABELS = {"easy": "Easy run", "intervals": "Intervals", "tempo": "Tempo", "long": "Long run", "race": "Race"}
EFFORT_LABELS = {"easy": "Easy for you", "moderate": "Moderate", "hard": "Hard for you"}
GARMIN_LABELS = {
    "RECOVERY": "recovery", "BASE": "base", "TEMPO": "tempo", "LACTATE_THRESHOLD": "threshold",
    "VO2MAX": "VO2 max", "ANAEROBIC_CAPACITY": "anaerobic", "SPEED": "speed",
}


def _fmt_pace(s: Optional[float]) -> str:
    if not s:
        return "?"
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def _metrics(a: Activity) -> Dict[str, Any]:
    try:
        return json.loads(a.metrics_json) if a.metrics_json else {}
    except ValueError:
        return {}


BREAK_TYPES = ("RWD_WALK", "RWD_STAND")
MIN_BREAK_S = 15          # shorter than this is a crossing or a watch blip, not having to stop
HARD_BREAK_SHARE = 0.10   # walked/stood this much of the run -> hard
HARD_BREAKS = (3, 0.07)   # ... or this many stops adding up to this share


def breaks_from_typed_splits(typed: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """
    Times he had to walk or stop in a run, from Garmin's run/walk/stand segments
    (get_activity_typed_splits). Walking and standing back to back count as one stop.
    """
    stops: List[float] = []
    current = 0.0
    for seg in list((typed or {}).get("splits") or []) + [{"type": "RWD_RUN"}]:
        kind = str(seg.get("type") or "")
        if kind in BREAK_TYPES:
            current += seg.get("duration") or 0.0
        elif kind == "RWD_RUN":
            if current >= MIN_BREAK_S:
                stops.append(current)
            current = 0.0
    return {"count": len(stops), "seconds": int(round(sum(stops)))}


def add_breaks(a: Activity, client) -> bool:
    """Stores the run's stops with its Garmin metrics. False when Garmin could not be read."""
    try:
        typed = client.get_activity_typed_splits(a.garmin_activity_id)
    except Exception:
        return False
    if not isinstance(typed, dict):
        return False
    a.metrics_json = json.dumps({**_metrics(a), "breaks": breaks_from_typed_splits(typed)})
    return True


def has_breaks(a: Activity) -> bool:
    return "breaks" in _metrics(a)


def _percentile(sorted_vals: List[float], v: float) -> float:
    if not sorted_vals:
        return 0.5
    return bisect_left(sorted_vals, v) / len(sorted_vals)


def _trimp(a: Activity, hr_max: float) -> Optional[float]:
    if not a.average_hr or not hr_max or hr_max <= ASSUMED_REST_HR:
        return None
    hrr = max(0.0, min(1.0, (a.average_hr - ASSUMED_REST_HR) / (hr_max - ASSUMED_REST_HR)))
    minutes = (a.moving_duration_seconds or a.duration_seconds or 0) / 60.0
    return minutes * hrr * 0.64 * math.exp(1.92 * hrr)


def _load(a: Activity, hr_max: float) -> Optional[float]:
    return a.training_load if a.training_load is not None else _trimp(a, hr_max)


def _laps_alternate(r: Optional[RunningActivity]) -> int:
    """Number of fast laps in a fast/slow pattern (0 if the run was steady)."""
    if not r or not r.splits or len(r.splits) < 4:
        return 0
    paces = [s.pace_sec_km for s in r.splits if s.pace_sec_km and s.distance_meters and s.distance_meters >= 50]
    if len(paces) < 4:
        return 0
    m = median(paces)
    if m <= 0 or pstdev(paces) / m < 0.12:
        return 0
    fast = [p < m * 0.92 for p in paces]
    switches = sum(1 for x, y in zip(fast, fast[1:]) if x != y)
    return sum(fast) if switches >= 3 else 0


def _climb_per_km(r: Optional[RunningActivity]) -> float:
    if not r or not r.distance_meters:
        return 0.0
    return (r.elevation_gain or 0.0) / (r.distance_meters / 1000.0)


def _efficiency(a: Activity) -> Optional[float]:
    """Metres covered per heartbeat (speed / HR), corrected a bit for climbing."""
    r = a.running
    if not r or not r.average_speed_mps or not a.average_hr:
        return None
    speed = r.average_speed_mps * (1 + 0.006 * _climb_per_km(r))  # ~0.6% per m/km of climb
    return speed * 60.0 / a.average_hr


def _cardiac_drift(r: Optional[RunningActivity]) -> Optional[float]:
    """Loss of efficiency (speed/HR) from the first to the second half of a steady run, as a fraction."""
    if not r or not r.splits or len(r.splits) < 4:
        return None
    laps = [s for s in r.splits if s.average_hr and s.pace_sec_km and s.distance_meters and s.distance_meters >= 200]
    if len(laps) < 4:
        return None
    half = len(laps) // 2

    def eff(ls):
        dist = sum(s.distance_meters for s in ls)
        secs = sum(s.distance_meters / 1000.0 * s.pace_sec_km for s in ls)
        hr = sum(s.average_hr * s.distance_meters for s in ls) / dist
        return (dist / secs) / hr if secs and hr else None

    first, second = eff(laps[:half]), eff(laps[half:])
    if not first or not second:
        return None
    return (first - second) / first


def performance(a: Activity, hist: "History", run_type: str) -> Dict[str, Any]:
    """How well he ran (not how hard): efficiency vs his history, HR drift, cadence, VO2 max trend."""
    r = a.running
    notes: List[str] = []
    level = "usual"
    dist = (r.distance_meters if r else 0.0) or 0.0
    eff = _efficiency(a)
    base = hist.usual_efficiency(dist) if dist and run_type != "intervals" else None
    if eff and base:
        diff = (eff - base) / base
        if diff >= 0.03:
            level = "above"
            notes.append(f"{diff:.0%} more distance per heartbeat than your usual for this distance: your fitness is showing.")
        elif diff <= -0.04:
            level = "below"
            notes.append(f"{-diff:.0%} less distance per heartbeat than usual: fatigue, heat, poor sleep or illness can do this.")
        else:
            notes.append("Pace for your heart rate in your usual range.")
    if _climb_per_km(r) >= 15:
        notes.append(f"Hilly: {int(r.elevation_gain or 0)} m of climbing (already taken into account).")
    if run_type in ("easy", "long", "tempo") and (a.duration_seconds or 0) >= 1800:
        drift = _cardiac_drift(r)
        if drift is not None:
            if drift >= 0.06:
                notes.append(f"Heart rate drifted {drift:.0%} in the second half: aerobic endurance to build (or heat/hydration).")
                if level == "usual":
                    level = "below" if drift >= 0.10 else level
            elif drift <= 0.03:
                notes.append("Steady heart rate to the end: good aerobic endurance.")
    cad, cad_base = (r.avg_cadence if r else None), hist.usual_cadence()
    if cad and cad_base and abs(cad - cad_base) / cad_base >= 0.04:
        notes.append(f"Cadence {int(cad)} spm vs your usual {int(cad_base)}.")
    vo2 = _metrics(a).get("vO2MaxValue")
    if vo2:
        prev = hist.vo2max_before(a.start_time_local)
        if prev and abs(float(vo2) - prev) >= 1:
            notes.append(f"Garmin VO2 max {float(vo2):g} ({'up' if float(vo2) > prev else 'down'} from {prev:g} a few weeks ago).")
        else:
            notes.append(f"Garmin VO2 max {float(vo2):g}.")
    labels = {"above": "Better than your usual", "usual": "Your usual level", "below": "Below your usual"}
    return {"level": level, "label": labels[level], "notes": notes}


def weekly_running_load(db: Session, day: date) -> Optional[Dict[str, Any]]:
    """Running load of the 7 days before `day` vs his average week of the previous 4 weeks."""
    end = datetime.combine(day, datetime.min.time())
    hist = load_history(db, end)
    acute, chronic = 0.0, 0.0
    for a in hist.runs:
        l = _load(a, hist.hr_max) if hist.hr_max else a.training_load
        if l is None:
            continue
        if a.start_time_local >= end - timedelta(days=7):
            acute += l
        elif a.start_time_local >= end - timedelta(days=35):
            chronic += l
    chronic /= 4.0
    if chronic <= 0:
        return None
    return {"acute": round(acute), "chronic": round(chronic), "ratio": round(acute / chronic, 2)}


def weekly_load_from_history(hist: "History", day: date) -> Optional[Dict[str, Any]]:
    """weekly_running_load for a past `day`, from an already loaded History (no extra queries)."""
    d_end = datetime.combine(day, datetime.min.time())
    acute = chronic = 0.0
    for a in hist.runs:
        if a.start_time_local >= d_end:
            continue
        l = _load(a, hist.hr_max) if hist.hr_max else a.training_load
        if l is None:
            continue
        if a.start_time_local >= d_end - timedelta(days=7):
            acute += l
        elif a.start_time_local >= d_end - timedelta(days=35):
            chronic += l
    chronic /= 4.0
    if chronic <= 0:
        return None
    return {"acute": round(acute), "chronic": round(chronic), "ratio": round(acute / chronic, 2)}


class History:
    """The runner's recent runs, for personal baselines."""

    def __init__(self, runs: List[Activity], threshold: Optional[float] = None):
        self.runs = runs
        maxes = sorted(a.max_hr for a in runs if a.max_hr)
        # robust max HR: the 2nd highest reading (one glitch doesn't move it)
        self.hr_max = float(maxes[-2] if len(maxes) >= 2 else maxes[-1]) if maxes else None
        # months of easy running never reach the real maximum: the threshold (about 90% of it) says more
        if self.hr_max and threshold:
            self.hr_max = max(self.hr_max, round(threshold / 0.90))
        self.avg_hr = median([a.average_hr for a in runs if a.average_hr]) if any(a.average_hr for a in runs) else None
        self.loads = sorted(l for l in (_load(a, self.hr_max) for a in runs) if l is not None)
        self.distances = sorted(a.running.distance_meters for a in runs if a.running and a.running.distance_meters)
        self.enough = len(runs) >= MIN_HISTORY

    def similar(self, distance_m: float) -> List[Activity]:
        return [a for a in self.runs if a.running and a.running.distance_meters
                and 0.6 <= a.running.distance_meters / max(distance_m, 1) <= 1.6]

    def usual_efficiency(self, distance_m: float) -> Optional[float]:
        """Median metres per heartbeat of his steady runs of a similar distance."""
        vals = [e for e in (_efficiency(a) for a in self.similar(distance_m) if not _laps_alternate(a.running)) if e]
        return median(vals) if len(vals) >= 4 else None

    def usual_cadence(self) -> Optional[float]:
        vals = [a.running.avg_cadence for a in self.runs if a.running and a.running.avg_cadence]
        return median(vals) if len(vals) >= 4 else None

    def vo2max_before(self, when: datetime) -> Optional[float]:
        """Last VO2 max Garmin gave at least 3 weeks before `when` (for the trend)."""
        older = [a for a in self.runs if a.start_time_local <= when - timedelta(days=21) and _metrics(a).get("vO2MaxValue")]
        if not older:
            return None
        return float(_metrics(max(older, key=lambda x: x.start_time_local))["vO2MaxValue"])

    def usual_pace(self, distance_m: float) -> Optional[float]:
        similar = [a.running.average_pace_sec_km for a in self.runs
                   if a.running and a.running.average_pace_sec_km and a.running.distance_meters
                   and 0.6 <= a.running.distance_meters / max(distance_m, 1) <= 1.6]
        return median(similar) if len(similar) >= 3 else None


@memoized
def _runs_from(db: Session, first: date) -> List[Activity]:
    """Runs since the 1st of a month: the histories a plan compares share the same query."""
    return (
        db.query(Activity)
        .options(joinedload(Activity.running).selectinload(RunningActivity.splits))
        .filter(Activity.activity_type == "RUNNING")
        .filter(Activity.start_time_local >= datetime.combine(first, datetime.min.time()))
        .order_by(Activity.start_time_local).all()
    )


@memoized
def load_history(db: Session, before: datetime, exclude_id: Optional[int] = None) -> History:
    since = before - timedelta(days=HISTORY_DAYS)
    runs = [a for a in _runs_from(db, since.date().replace(day=1)) if since <= a.start_time_local < before and a.id != exclude_id]
    from .targets import threshold_hr

    return History(runs, threshold_hr(db))


def _planned_for(db: Session, day: date) -> Optional[Dict[str, Any]]:
    return _planned_info(db.query(PlannedRun).filter(PlannedRun.run_date == day).first())


SHORT_RUN = 0.90       # did less than this much of the planned distance -> at least moderate
VERY_SHORT_RUN = 0.75  # ... less than this -> hard: he couldn't finish it


def planned_meters(session: Optional[Dict[str, Any]]) -> Optional[float]:
    """Distance of a pasted session; None when some part of it is measured by time or lap button."""
    def total(steps) -> Optional[float]:
        out = 0.0
        for s in steps or []:
            if "repeat" in s:
                inner = total(s.get("steps"))
                if inner is None:
                    return None
                out += inner * int(s.get("repeat") or 1)
            elif s.get("end") == "distance" and s.get("value"):
                out += float(s["value"])
            else:
                return None
        return out

    return (total((session or {}).get("steps")) or None) if session else None


def _planned_info(row: Optional[PlannedRun]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    session = json.loads(row.workout_json) if row.workout_json else None
    return {"kind": row.kind, "title": row.title, "distance_m": planned_meters(session),
            "has_repeats": bool(session and any("repeat" in s for s in session.get("steps", [])))}


def analyze(a: Activity, hist: History, planned: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    r = a.running
    m = _metrics(a)
    reasons: List[str] = []
    hard_votes, easy_votes = 0, 0
    dist = (r.distance_meters if r else 0.0) or 0.0
    pace = r.average_pace_sec_km if r else None
    hr_max = hist.hr_max or (float(a.max_hr) if a.max_hr else None)

    # --- Garmin's own, personalized metrics
    te_a, te_an = a.aerobic_te, a.anaerobic_te
    if te_a is not None:
        level = "high" if te_a >= 3.8 else "moderate" if te_a >= 2.8 else "low"
        txt = f"Garmin Training Effect {te_a:.1f} aerobic"
        if te_an is not None:
            txt += f" / {te_an:.1f} anaerobic"
        label = GARMIN_LABELS.get(str(m.get("trainingEffectLabel") or "").upper())
        if label:
            txt += f", main benefit: {label}"
        reasons.append(f"{txt} ({level}).")
        if te_a >= 3.8 or (te_an or 0) >= 2.5:
            hard_votes += 2
        elif te_a < 2.8 and (te_an or 0) < 1.5:
            easy_votes += 2

    rpe = m.get("directWorkoutRpe")
    if rpe is not None:
        rpe_10 = float(rpe) / 10 if float(rpe) > 10 else float(rpe)  # Garmin stores 10-100
        reasons.append(f"You rated it {rpe_10:g}/10 on the watch.")
        if rpe_10 >= 7:
            hard_votes += 2
        elif rpe_10 <= 4:
            easy_votes += 2

    zones = [m.get(f"hrTimeInZone_{i}") for i in range(1, 6)]
    if any(z for z in zones):
        total = sum(z or 0 for z in zones) or 1
        high = ((zones[3] or 0) + (zones[4] or 0)) / total
        low = ((zones[0] or 0) + (zones[1] or 0)) / total
        if high >= 0.30:
            reasons.append(f"{high:.0%} of the time in HR zones 4-5.")
            hard_votes += 1
        elif low >= 0.75:
            reasons.append(f"{low:.0%} of the time in HR zones 1-2.")
            easy_votes += 1

    # --- compared with the runner's own history
    load = _load(a, hr_max) if hr_max else a.training_load
    if load is not None and hist.enough and hist.loads:
        p = _percentile(hist.loads, load)
        what = "training load" if a.training_load is not None else "effort score (time x heart rate)"
        reasons.append(f"Its {what} is higher than {p:.0%} of your runs in the last 4 months.")
        if p >= 0.75:
            hard_votes += 2
        elif p <= 0.40:
            easy_votes += 1

    if a.average_hr and hr_max:
        pct = a.average_hr / hr_max
        usual = f" (you usually average {int(hist.avg_hr)})" if hist.avg_hr else ""
        reasons.append(f"Average HR {a.average_hr} bpm = {pct:.0%} of your max ({int(hr_max)}){usual}.")
        if pct >= 0.87:
            hard_votes += 1
        elif pct < 0.78:
            easy_votes += 1

    usual_pace = hist.usual_pace(dist) if dist else None
    if pace and usual_pace:
        diff = (usual_pace - pace) / usual_pace
        if diff >= 0.05:
            reasons.append(f"Pace {_fmt_pace(pace)}/km, faster than your usual {_fmt_pace(usual_pace)} for this distance.")
            hard_votes += 1
        elif diff <= -0.05:
            reasons.append(f"Pace {_fmt_pace(pace)}/km, easier than your usual {_fmt_pace(usual_pace)} for this distance.")
            easy_votes += 1

    # --- coming back after a break (injury, holidays): the comparison is with the level before it
    last_before = max((h.start_time_local for h in hist.runs if h.start_time_local < a.start_time_local), default=None)
    gap_days = (a.start_time_local - last_before).days if last_before else None
    comeback = gap_days is not None and gap_days >= 28
    if comeback:
        reasons.insert(0, f"First run after {gap_days // 7} weeks without running: compared with your level before the break, "
                          "so feeling it harder is normal. Legs get extra care in the gym.")

    # --- what kind of run it was
    fast_laps = _laps_alternate(r)
    t = (a.activity_name or "").lower()
    # note: Garmin's Spanish default name "Carrera" just means "Run", so only "race" counts
    if (planned and planned.get("kind") == "race") or "race" in t:
        run_type = "race"
    elif fast_laps or (planned and planned.get("has_repeats")) or "interval" in t or "fartlek" in t or "serie" in t:
        run_type = "intervals"
        reasons.append(f"Fast/slow laps ({fast_laps} fast): intervals." if fast_laps else "Planned as intervals.")
    elif dist >= max(14000.0, hist.distances[int(len(hist.distances) * 0.85)] if len(hist.distances) >= 5 else 14000.0):
        run_type = "long"
        reasons.append(f"{dist / 1000:.1f} km: one of your longest runs.")
    elif "tempo" in t or (a.average_hr and hr_max and a.average_hr / hr_max >= 0.85 and (a.duration_seconds or 0) >= 1200):
        run_type = "tempo"
    else:
        run_type = "easy"  # what was done decides: a planned "long" that ended up short is not a long run

    # intervals/races add fatigue when the data confirms it (laps or a planned session), not just the name
    if run_type == "race" or (run_type == "intervals" and (fast_laps or (planned and planned.get("has_repeats")))):
        hard_votes += 1
    if run_type == "long":
        hard_votes += 1

    if hard_votes >= 3 and hard_votes > easy_votes:
        effort = "hard"
    elif (easy_votes >= 2 and easy_votes > hard_votes) or (hard_votes == 0 and run_type == "easy"):
        effort = "easy"  # a plain run with nothing pointing to a hard effort is easy for this runner
    else:
        effort = "moderate"

    # Having to walk or stop says more than heart rate or training effect (intervals plan their walks)
    stops = m.get("breaks") or {}
    seconds = stops.get("seconds") or 0
    share = seconds / a.duration_seconds if a.duration_seconds else 0.0
    if run_type != "intervals" and stops.get("count") and seconds >= 30:
        if share >= HARD_BREAK_SHARE or (stops["count"] >= HARD_BREAKS[0] and share >= HARD_BREAKS[1]):
            effort = "hard"
        elif effort == "easy":
            effort = "moderate"
        times = "time" if stops["count"] == 1 else "times"
        reasons.insert(0, f"You had to walk or stop {stops['count']} {times} ({seconds // 60}:{seconds % 60:02d} min, "
                          f"{share:.0%} of the run).")

    # Cutting the run short says he was tired, even if the heart rate looks calm
    goal = (planned or {}).get("distance_m")
    if goal and dist and dist < goal * SHORT_RUN:
        if dist < goal * VERY_SHORT_RUN:
            effort = "hard"
        elif effort == "easy":
            effort = "moderate"
        reasons.insert(0, f"You did {dist / 1000:.1f} of the {goal / 1000:.1f} km planned ({dist / goal:.0%}).")

    verdict = {
        "easy": "Easy for you: you usually run like this, legs should be fine for the gym.",
        "moderate": "Moderate for you: a bit of fatigue in the legs, loads are kept with some reps in reserve.",
        "hard": "Hard for you: expect tired legs. The next leg/glute day is held or goes lighter.",
    }[effort]

    perf = performance(a, hist, run_type)
    if comeback and perf["level"] == "below":
        perf["notes"].append("Normal after a break: it comes back in a few weeks of easy running.")
    return {
        "comeback": comeback,
        "performance": perf,
        "activity_id": a.id,
        "date": a.start_time_local.date().isoformat(),
        "type": run_type,
        "type_label": TYPE_LABELS[run_type],
        "effort": effort,
        "effort_label": EFFORT_LABELS[effort],
        "verdict": verdict,
        "reasons": reasons,
        "data_source": "garmin" if te_a is not None else "history" if hist.enough else "basic",
        "planned": planned,
    }


def analyze_activity(db: Session, a: Activity) -> Dict[str, Any]:
    hist = load_history(db, a.start_time_local, exclude_id=a.id)
    return analyze(a, hist, _planned_for(db, a.start_time_local.date()))


def analyze_many(db: Session, acts: Iterable[Activity]) -> Dict[int, Dict[str, Any]]:
    """Several runs at once (one history load); each run is compared with the runs before it."""
    acts = sorted(acts, key=lambda x: x.start_time_local)
    if not acts:
        return {}
    hist_all = load_history(db, acts[-1].start_time_local + timedelta(seconds=1))
    days = {a.start_time_local.date() for a in acts}
    planned = {p.run_date: p for p in db.query(PlannedRun).filter(PlannedRun.run_date.in_(days))}
    from .targets import threshold_hr

    threshold = threshold_hr(db)
    out = {}
    for a in acts:
        before = [h for h in hist_all.runs if h.start_time_local < a.start_time_local
                  and h.start_time_local >= a.start_time_local - timedelta(days=HISTORY_DAYS)]
        out[a.id] = analyze(a, History(before, threshold), _planned_info(planned.get(a.start_time_local.date())))
    return out
