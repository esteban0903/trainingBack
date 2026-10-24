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
from datetime import date, datetime, timedelta
from statistics import median, pstdev
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session, selectinload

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


class History:
    """The runner's recent runs, for personal baselines."""

    def __init__(self, runs: List[Activity]):
        self.runs = runs
        maxes = sorted(a.max_hr for a in runs if a.max_hr)
        # robust max HR: the 2nd highest reading (one glitch doesn't move it)
        self.hr_max = float(maxes[-2] if len(maxes) >= 2 else maxes[-1]) if maxes else None
        self.avg_hr = median([a.average_hr for a in runs if a.average_hr]) if any(a.average_hr for a in runs) else None
        self.loads = sorted(l for l in (_load(a, self.hr_max) for a in runs) if l is not None)
        self.distances = sorted(a.running.distance_meters for a in runs if a.running and a.running.distance_meters)
        self.enough = len(runs) >= MIN_HISTORY

    def usual_pace(self, distance_m: float) -> Optional[float]:
        similar = [a.running.average_pace_sec_km for a in self.runs
                   if a.running and a.running.average_pace_sec_km and a.running.distance_meters
                   and 0.6 <= a.running.distance_meters / max(distance_m, 1) <= 1.6]
        return median(similar) if len(similar) >= 3 else None


def load_history(db: Session, before: datetime, exclude_id: Optional[int] = None) -> History:
    q = (
        db.query(Activity)
        .options(selectinload(Activity.running).selectinload(RunningActivity.splits))
        .filter(Activity.activity_type == "RUNNING")
        .filter(Activity.start_time_local < before, Activity.start_time_local >= before - timedelta(days=HISTORY_DAYS))
    )
    runs = [a for a in q.all() if a.id != exclude_id]
    return History(runs)


def _planned_for(db: Session, day: date) -> Optional[Dict[str, Any]]:
    row = db.query(PlannedRun).filter(PlannedRun.run_date == day).first()
    if not row:
        return None
    session = json.loads(row.workout_json) if row.workout_json else None
    return {"kind": row.kind, "title": row.title, "has_repeats": bool(session and any("repeat" in s for s in session.get("steps", [])))}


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

    verdict = {
        "easy": "Easy for you: you usually run like this, legs should be fine for the gym.",
        "moderate": "Moderate for you: a bit of fatigue in the legs, loads are kept with some reps in reserve.",
        "hard": "Hard for you: expect tired legs. The next leg/glute day is held or goes lighter.",
    }[effort]

    return {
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
    out = {}
    for a in acts:
        before = [h for h in hist_all.runs if h.start_time_local < a.start_time_local
                  and h.start_time_local >= a.start_time_local - timedelta(days=HISTORY_DAYS)]
        out[a.id] = analyze(a, History(before), _planned_for(db, a.start_time_local.date()))
    return out
