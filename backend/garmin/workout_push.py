"""
Gym Workouts -> Garmin Connect
==============================
Keeps the user's own Garmin strength workouts (the ones they built and train
with) in sync with the app's suggestions, and schedules the next one in the
Garmin calendar so it shows up on the watch.

* Only gym splits (chest, legs, back, glutes, shoulders). Running and therapy
  workouts are never touched.
* For each split, the most recently edited workout with that name is used
  ("Copia de ..." duplicates are ignored).
* The workout structure stays as built: order, supersets and rests. Working sets
  get the weight (always lb), target reps, number of sets and a short note;
  warm-ups follow the working weight, or are exactly what the user set up in the
  app (workouts/warmups.py).
* Every update is logged with a full backup of the workout as it was.
"""

import copy
import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..workouts.increments import min_weight, weight_increment
from ..workouts.warmups import clean_sets, ramp, ramp_weight, rules_for, save_rules, sets_for_today
from ..analytics.plan import get_today_plan
from ..database.models import GarminWorkoutPush
from ..database.models import AppMeta
from ..workouts.naming import DEFAULT_ROTATION, _norm, classify_split_from_name, parts_of
from ..workouts.rules import resolve_exercise_info
from ..workouts.units import relabel_pounds, reps_per_leg

logger = logging.getLogger("garmin_workout_push")

LB_PER_KG = 2.20462262
POUND_UNIT = {"unitId": 9, "unitKey": "pound", "factor": 453.59237}
NOTE_MAX_CHARS = 120


def local_today() -> date:
    """Today in the user's timezone (the server/cron runs in UTC)."""
    tz_name = os.getenv("APP_TZ", "America/Bogota")
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name)).date()
    except Exception:
        return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


# ---------------- Workout templates ----------------

def find_templates(workouts: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """split -> most recently edited Garmin strength workout for it."""
    out: Dict[str, Dict[str, Any]] = {}
    for w in workouts:
        if (w.get("sportType") or {}).get("sportTypeKey") != "strength_training":
            continue
        name = w.get("workoutName") or ""
        if _norm(name).startswith("copia"):
            continue
        split = classify_split_from_name(name)
        if split not in DEFAULT_ROTATION:
            continue
        stamp = w.get("updatedDate") or w.get("createdDate") or ""
        if split not in out or stamp > (out[split].get("updatedDate") or out[split].get("createdDate") or ""):
            out[split] = w
    return out


def _exec_steps(steps: List[Dict[str, Any]], parent: Optional[Dict[str, Any]] = None) -> Iterator[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    for s in steps:
        if s.get("type") == "RepeatGroupDTO":
            yield from _exec_steps(s.get("workoutSteps") or [], s)
        else:
            yield s, parent


def _all_steps(workout: Dict[str, Any]) -> List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    out = []
    for seg in workout.get("workoutSegments") or []:
        out.extend(_exec_steps(seg.get("workoutSteps") or []))
    return out


def _weight_lb(step: Dict[str, Any]) -> Optional[float]:
    v = step.get("weightValue")
    if v is None:
        return None
    unit = (step.get("weightUnit") or {}).get("unitKey")
    return float(v) * LB_PER_KG if unit == "kilogram" else float(v)


def to_pounds(workout: Dict[str, Any]) -> int:
    """Converts every weight of the workout to lb (rounded to 0.5). Returns how many steps changed."""
    n = relabel_pounds([s for s, _ in _all_steps(workout)], POUND_UNIT)
    for step, _ in _all_steps(workout):
        unit = (step.get("weightUnit") or {}).get("unitKey")
        if unit == "pound" or not step.get("weightUnit"):
            continue
        w = _weight_lb(step)
        if w is not None:
            step["weightValue"] = round(w * 2) / 2
        step["weightUnit"] = dict(POUND_UNIT)
        n += 1
    return n


def count_one_leg(workout: Dict[str, Any]) -> None:
    """Lunges and step-ups: the target is the reps of each leg, never both added up."""
    for step, _ in _all_steps(workout):
        if (step.get("endCondition") or {}).get("conditionTypeKey") == "reps" and step.get("endConditionValue"):
            step["endConditionValue"] = float(reps_per_leg(step.get("exerciseName") or step.get("category"),
                                                           int(step["endConditionValue"])))


def _is_exercise(step: Dict[str, Any]) -> bool:
    kind = (step.get("stepType") or {}).get("stepTypeKey")
    return kind in ("interval", "warmup") and bool(step.get("category") or step.get("exerciseName"))


def _top_reps(reps: str) -> Optional[int]:
    nums = [int(n) for n in re.findall(r"\d+", reps or "")]
    return max(nums) if nums else None


def _fmt_sets(sets: List[Dict[str, Any]]) -> str:
    """[{140,12},{140,11},{130,9}] -> '140: 12-11, 130: 9' (bodyweight -> 'BW')."""
    groups: List[Tuple[float, List[int]]] = []
    for s in sets:
        w = round(float(s.get("weight") or 0.0), 1)
        if groups and abs(groups[-1][0] - w) < 0.01:
            groups[-1][1].append(int(s.get("reps") or 0))
        else:
            groups.append((w, [int(s.get("reps") or 0)]))
    return ", ".join(f"{(f'{w:g}' if w > 0 else 'BW')}: {'-'.join(map(str, reps))}" for w, reps in groups) or "-"


def _note(ex: Dict[str, Any], workout_weight: float = 0.0) -> str:
    """
    Short note on the watch (it only shows ~120 characters), e.g.
    'Hoy 140: 12-11-10, 130: 9 | Antes 130: 12-12-12, 120: 10 | +10 lb'
    """
    from ..recommendations.engine import build_set_plan

    sug, last = ex["suggestion"], ex["last"]
    if sug.get("action") == "SKIP":
        if sug.get("fatigue_skip"):
            return "SALTAR hoy - mucho cansancio"
        inj = sug.get("injury_adjustment") or {}
        return f"SALTAR hoy - lesion ({inj.get('label', 'ver app')})"[:NOTE_MAX_CHARS]
    assist = ex.get("assist_lb")
    if assist:  # machine-assisted: the weight is what the machine takes off
        return f"Asistido {assist:g} lb | {sug.get('suggested_sets', '')}x{sug.get('suggested_reps', '')}"[:NOTE_MAX_CHARS]
    plan = sug.get("set_plan")
    if not plan or (sug.get("suggested_weight", 0) <= 0 < workout_weight):
        plan = build_set_plan(sug, last, workout_weight)
    before = [s for s in (last.get("sets") or []) if s.get("reps", 0) > 0] or [
        {"weight": last["weight"], "reps": r} for r in last.get("reps_at_top") or []
    ]
    today_w = plan[0]["weight"] if plan else sug["suggested_weight"]
    delta = round(today_w - (last.get("weight") or 0.0), 1)
    action = sug["action"]
    tags = []
    if sug.get("injury_adjustment"):
        tags.append("lesion")
    elif (sug.get("comeback") or {}).get("days_off"):
        tags.append(f"pausa {sug['comeback']['days_off'] // 7}sem")
    if action == "ADD_REPS":
        tags.append("+1 rep")
    elif today_w <= 0:
        tags.append("menos reps" if action == "DELOAD" else "mismas reps")
    elif delta > 0:
        tags.append(f"+{delta:g} lb")
    elif delta < 0:
        tags.append(f"{delta:g} lb")
    else:
        tags.append("mismo peso")
    adj = sug.get("running_adjustment")
    if adj and adj["level"] in ("fatigued", "heavy"):
        tags.append("RIR 2")
    note = f"Hoy {_fmt_sets(plan)} | Antes {_fmt_sets(before)} | {' '.join(tags)}"
    if len(note) > NOTE_MAX_CHARS:  # long drop-set chains: drop the 'before' part first
        note = f"Hoy {_fmt_sets(plan)} | {' '.join(tags)}"
    return note[:NOTE_MAX_CHARS]


def _set_iterations(working, key: str, workout_name: str, raw_max: Dict[str, float], sug: Dict[str, Any],
                    by_key: Dict[str, Dict[str, Any]]) -> bool:
    """
    Sets the repeat count of the exercise's working block to the suggested sets.
    Only when all working sets sit in one repeat block. In a superset the count is
    shared: it changes if every exercise in the block asks for the same sets, or goes
    down to the highest of them when all ask for fewer than the block has.
    """
    sets = int(sug.get("suggested_sets") or 0)
    groups = {id(p): p for _, p in working if p is not None}
    if sug.get("action") == "SKIP" or not 1 <= sets <= 10 or len(groups) != 1 or any(p is None for _, p in working):
        return False
    group = next(iter(groups.values()))
    kids = [s for s, _ in _exec_steps(group.get("workoutSteps") or []) if _is_exercise(s)]
    wanted = [sets]
    for s in kids:
        other = resolve_exercise_info(_raw_of(s), s.get("category") or "", workout_name,
                                      best_weight_lb=raw_max.get(_raw_of(s), 0.0))[0]
        if other == key:
            continue
        o = (by_key.get(other) or {}).get("suggestion") or {}
        if o.get("action") == "SKIP" or not o.get("suggested_sets"):
            return False
        wanted.append(int(o["suggested_sets"]))
    if len(set(wanted)) > 1:
        sets = max(wanted)
        if sets >= int(group.get("numberOfIterations") or 0):
            return False
    if group.get("numberOfIterations") == sets:
        return False
    group["numberOfIterations"] = sets
    group["endConditionValue"] = float(sets)
    return True


def _warmup_steps(items):
    """
    The warm-ups among the steps of one exercise (in workout order): steps marked as warm-up,
    plus lighter ones done before the first working set (lighter sets after it are back-offs).
    """
    top = max([(_weight_lb(s) or 0.0) for s, _ in items] or [0.0])
    out, started = [], False
    for s, p in items:
        kind = (s.get("stepType") or {}).get("stepTypeKey")
        lighter = (_weight_lb(s) or 0.0) < top - 0.5
        if kind == "interval" and not lighter:
            started = True
        elif kind == "warmup" or (not started and lighter):
            out.append((s, p))
    return out if started else []


def _write_warmup(step: Dict[str, Any], weight: float, reps: Optional[int], n: int, total: int) -> None:
    if weight > 0:
        step["weightValue"] = float(weight)
        step["weightUnit"] = dict(POUND_UNIT)
    else:
        step.pop("weightValue", None)
        step.pop("weightUnit", None)
    if reps:
        if (step.get("endCondition") or {}).get("conditionTypeKey") != "reps":
            step["endCondition"] = {"conditionTypeId": 10, "conditionTypeKey": "reps"}
        step["endConditionValue"] = float(reps)
    step["description"] = f"Calentamiento {n}/{total}" + (f": {weight:g} lb" if weight > 0 else "")


def _ramp_warmups(warm, key: str, working_lb: float) -> None:
    """Warm-up weights follow the day's working weight; their number and reps stay as built."""
    weighted = [s for s, _ in warm if (_weight_lb(s) or 0.0) > 0]
    if working_lb <= 0 or not weighted:
        return
    inc, floor = weight_increment(key), min_weight(key)
    for i, (step, pct) in enumerate(zip(weighted, ramp(len(weighted)))):
        _write_warmup(step, ramp_weight(pct, working_lb, inc, floor), None, i + 1, len(weighted))


def _exercise_items(workout: Dict[str, Any]) -> Dict[str, list]:
    """exercise key -> [(step, repeat block)] in workout order."""
    name = workout.get("workoutName") or ""
    steps = [(s, p) for s, p in _all_steps(workout) if _is_exercise(s)]
    raw_max: Dict[str, float] = {}
    for s, _ in steps:
        raw_max[_raw_of(s)] = max(raw_max.get(_raw_of(s), 0.0), _weight_lb(s) or 0.0)
    out: Dict[str, list] = {}
    for s, p in steps:
        out.setdefault(_step_key(s, name, raw_max), []).append((s, p))
    return out


def warmups_of(workout: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """exercise key -> its warm-up sets one by one: [{weight (lb), reps}]."""
    out = {}
    for key, items in _exercise_items(workout).items():
        rows = []
        for s, p in _warmup_steps(items):
            alone = p is not None and len([k for k, _ in _exec_steps(p.get("workoutSteps") or []) if _is_exercise(k)]) == 1
            times = int(p.get("numberOfIterations") or 1) if alone else 1
            reps = int(s.get("endConditionValue") or 0) if (s.get("endCondition") or {}).get("conditionTypeKey") == "reps" else 0
            rows += [{"weight": round((_weight_lb(s) or 0.0) * 2) / 2, "reps": reps}] * times
        out[key] = rows
    return out


def _working_weights(workout: Dict[str, Any]) -> Dict[str, float]:
    return {k: round(max((_weight_lb(s) or 0.0) for s, _ in items) * 2) / 2
            for k, items in _exercise_items(workout).items()}


def set_warmups(workout: Dict[str, Any], key: str, rows: List[Dict[str, Any]]) -> bool:
    """Replaces the warm-ups of an exercise with `rows` (empty = none). False if it isn't in the workout."""
    items = _exercise_items(workout).get(key)
    if not items:
        return False
    warm = _warmup_steps(items)
    warm_ids = {id(s) for s, _ in warm}
    working = next((s for s, _ in items if id(s) not in warm_ids), None)
    if working is None:
        return False
    rest = next((k for _, p in warm if p is not None for k in p.get("workoutSteps") or []
                 if (k.get("stepType") or {}).get("stepTypeKey") == "rest"), None)
    rest = copy.deepcopy(rest) if rest else None
    for seg in workout.get("workoutSegments") or []:
        seg["workoutSteps"] = _prune(seg.get("workoutSteps") or [], lambda st: id(st) in warm_ids)

    new = []
    for i, row in enumerate(rows):
        group = _new_group(workout, working.get("category") or "", working.get("exerciseName") or "", 1, int(row["reps"]), 0.0, "")
        step = group["workoutSteps"][0]
        step["stepType"] = {"stepTypeId": STEP_IDS["warmup"], "stepTypeKey": "warmup"}
        _write_warmup(step, float(row["weight"]), int(row["reps"]), i + 1, len(rows))
        if rest:
            group["workoutSteps"][1] = {k: v for k, v in copy.deepcopy(rest).items() if k != "stepId"}
        new.append(group)
    for seg in workout.get("workoutSegments") or []:
        top = seg.get("workoutSteps") or []
        for i, node in enumerate(top):
            inside = node is working or any(k is working for k, _ in _exec_steps(node.get("workoutSteps") or []))
            if inside:
                seg["workoutSteps"] = top[:i] + new + top[i:]
                _renumber(workout)
                return True
    return False


def apply_plan(workout: Dict[str, Any], exercises: List[Dict[str, Any]], description: Optional[str] = None) -> Dict[str, Any]:
    """
    Writes the plan into the workout (in place): working-set weight + target reps
    + number of sets (when the exercise has its own repeat block) + note. Returns a
    summary of what changed and what could not be matched.
    """
    name = workout.get("workoutName") or ""
    by_key = {e["exercise_key"]: e for e in exercises if e.get("exercise_key")}
    steps = [(s, p) for s, p in _all_steps(workout) if _is_exercise(s)]

    # Heaviest weight per raw exercise in this workout (same idea as the activity parser).
    raw_max: Dict[str, float] = {}
    for s, _ in steps:
        raw = (s.get("exerciseName") or s.get("category") or "").upper()
        raw_max[raw] = max(raw_max.get(raw, 0.0), _weight_lb(s) or 0.0)

    groups: Dict[str, List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]] = {}
    for s, p in steps:
        raw = (s.get("exerciseName") or s.get("category") or "").upper()
        key, _, _ = resolve_exercise_info(raw, s.get("category") or "", name, best_weight_lb=raw_max[raw])
        groups.setdefault(key, []).append((s, p))

    changes, unmatched = [], []
    for key, items in groups.items():
        ex = by_key.get(key)
        if not ex:
            unmatched.append(key)
            continue
        sug = ex["suggestion"]
        top = max((_weight_lb(s) or 0.0) for s, _ in items)
        # Working sets = interval steps at the heaviest weight; lighter ramp-ups and warm-ups stay as built.
        working = [
            (s, p) for s, p in items
            if (s.get("stepType") or {}).get("stepTypeKey") == "interval" and (_weight_lb(s) or 0.0) >= top - 0.5
        ]
        if not working:
            continue
        warm = _warmup_steps(items)  # found before the working weight changes
        note = _note(ex, top)
        new_reps = None if sug["action"] == "SKIP" else _top_reps(sug["suggested_reps"])
        before = working[0][0]
        entry = {
            "exercise": ex["name"],
            "exercise_key": key,
            "action": sug["action"],
            "from_weight": round(_weight_lb(before) or 0.0, 1),
            "to_weight": sug["suggested_weight"] if sug["suggested_weight"] > 0 else round(top, 1),
            "from_reps": before.get("endConditionValue"),
            "to_reps": new_reps,
            "sets_in_workout": sum((p or {}).get("numberOfIterations") or 1 for s, p in working),
            "suggested_sets": sug["suggested_sets"],
            "note": note,
        }
        for s, _ in working:
            if sug["suggested_weight"] > 0:
                s["weightValue"] = float(sug["suggested_weight"])
                s["weightUnit"] = dict(POUND_UNIT)
            if new_reps and (s.get("endCondition") or {}).get("conditionTypeKey") == "reps":
                s["endConditionValue"] = float(new_reps)
            s["description"] = note
        entry["sets_changed"] = _set_iterations(working, key, name, raw_max, sug, by_key)
        if sug["action"] != "SKIP":
            _ramp_warmups(warm, key, sug["suggested_weight"] if sug["suggested_weight"] > 0 else top)
        changes.append(entry)

    if description is not None:
        workout["description"] = description[:500]
    matched = {c["exercise_key"] for c in changes}
    return {
        "changes": changes,
        "unmatched_in_workout": unmatched,
        "not_in_workout": [e["name"] for e in exercises if e.get("exercise_key") not in matched and not e.get("skipped_last_time")],
    }


# ---------------- Edits made in the app before sending ----------------

STEP_IDS = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4, "rest": 5, "repeat": 6}
DEFAULT_REST_S = 90.0


def _raw_of(step: Dict[str, Any]) -> str:
    return (step.get("exerciseName") or step.get("category") or "").upper()


def _step_key(step: Dict[str, Any], workout_name: str, raw_max: Dict[str, float]) -> str:
    raw = _raw_of(step)
    return resolve_exercise_info(raw, step.get("category") or "", workout_name, best_weight_lb=raw_max.get(raw, 0.0))[0]


def _prune(steps: List[Dict[str, Any]], drop) -> List[Dict[str, Any]]:
    """Removes exercise steps for which drop(step) is true (and the rest right after them, and emptied groups)."""
    out: List[Dict[str, Any]] = []
    just_dropped = False
    for s in steps:
        if s.get("type") == "RepeatGroupDTO":
            kids = _prune(s.get("workoutSteps") or [], drop)
            if not any(_is_exercise(k) for k, _ in _exec_steps(kids)):
                just_dropped = True
                continue
            s["workoutSteps"] = kids
            out.append(s)
            just_dropped = False
        elif _is_exercise(s) and drop(s):
            just_dropped = True
        elif just_dropped and (s.get("stepType") or {}).get("stepTypeKey") == "rest":
            just_dropped = False  # the rest that followed the removed exercise
        else:
            out.append(s)
            just_dropped = False
    return out


def _renumber(workout: Dict[str, Any]) -> None:
    n = 0

    def walk(steps: List[Dict[str, Any]]) -> None:
        nonlocal n
        for s in steps:
            n += 1
            s["stepOrder"] = n
            if s.get("type") == "RepeatGroupDTO":
                walk(s.get("workoutSteps") or [])

    for seg in workout.get("workoutSegments") or []:
        walk(seg.get("workoutSteps") or [])


def _find_rest(workout: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    def walk(steps):
        for s in steps:
            if s.get("type") == "RepeatGroupDTO":
                r = walk(s.get("workoutSteps") or [])
                if r:
                    return r
            elif (s.get("stepType") or {}).get("stepTypeKey") == "rest":
                return s
        return None

    for seg in workout.get("workoutSegments") or []:
        r = walk(seg.get("workoutSteps") or [])
        if r:
            return r
    return None


def _new_group(workout: Dict[str, Any], category: str, exercise: str, sets: int, reps: int, weight_lb: float, note: str) -> Dict[str, Any]:
    interval: Dict[str, Any] = {
        "type": "ExecutableStepDTO", "stepOrder": 0, "childStepId": 1,
        "stepType": {"stepTypeId": STEP_IDS["interval"], "stepTypeKey": "interval"},
        "endCondition": {"conditionTypeId": 10, "conditionTypeKey": "reps"},
        "endConditionValue": float(reps),
        "category": category, "exerciseName": exercise,
        "description": note[:NOTE_MAX_CHARS],
    }
    if weight_lb > 0:
        interval["weightValue"] = float(weight_lb)
        interval["weightUnit"] = dict(POUND_UNIT)
    tpl_rest = _find_rest(workout)
    rest = copy.deepcopy(tpl_rest) if tpl_rest else {
        "type": "ExecutableStepDTO", "stepOrder": 0,
        "stepType": {"stepTypeId": STEP_IDS["rest"], "stepTypeKey": "rest"},
        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
        "endConditionValue": DEFAULT_REST_S,
    }
    for k in ("stepId", "category", "exerciseName", "weightValue", "weightUnit", "description"):
        rest.pop(k, None)
    rest["childStepId"] = 1
    return {
        "type": "RepeatGroupDTO", "stepOrder": 0, "childStepId": 1,
        "stepType": {"stepTypeId": STEP_IDS["repeat"], "stepTypeKey": "repeat"},
        "numberOfIterations": int(sets), "endConditionValue": float(sets),
        "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations"},
        "skipLastRestStep": False, "smartRepeat": False,
        "workoutSteps": [interval, rest],
    }


def apply_overrides(workout: Dict[str, Any], overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Edits the user made in the app, applied on top of the plan:
      remove: [exercise_key]                      -> exercise taken out of the routine
      edit:   {exercise_key: {sets, reps, weight}} -> its working sets (weight in lb)
      add:    [{category, exercise, sets, reps, weight}] -> new exercise at the end
      warmups: {exercise_key: [{weight, reps}]}    -> exactly these warm-ups ([] = none, null = automatic)
    """
    result: Dict[str, Any] = {"removed": [], "edited": [], "added": [], "warnings": []}
    if not overrides:
        return result
    name = workout.get("workoutName") or ""
    raw_max: Dict[str, float] = {}
    for s, _ in _all_steps(workout):
        if _is_exercise(s):
            raw_max[_raw_of(s)] = max(raw_max.get(_raw_of(s), 0.0), _weight_lb(s) or 0.0)

    remove = set(overrides.get("remove") or [])
    if remove:
        present = {_step_key(s, name, raw_max) for s, _ in _all_steps(workout) if _is_exercise(s)}
        for seg in workout.get("workoutSegments") or []:
            seg["workoutSteps"] = _prune(seg.get("workoutSteps") or [], lambda st: _step_key(st, name, raw_max) in remove)
        result["removed"] = sorted(remove & present)
        result["warnings"] += [f"{k} was not in the Garmin workout" for k in sorted(remove - present)]

    for key, vals in (overrides.get("edit") or {}).items():
        if key in remove:
            continue
        items = [(s, p) for s, p in _all_steps(workout) if _is_exercise(s) and _step_key(s, name, raw_max) == key]
        top = max([(_weight_lb(s) or 0.0) for s, _ in items] or [0.0])
        working = [
            (s, p) for s, p in items
            if (s.get("stepType") or {}).get("stepTypeKey") == "interval" and (_weight_lb(s) or 0.0) >= top - 0.5
        ]
        if not working:
            result["warnings"].append(f"{key}: not found in the Garmin workout, nothing edited")
            continue
        weight, reps, sets = vals.get("weight"), vals.get("reps"), vals.get("sets")
        for s, _ in working:
            if weight is not None and float(weight) > 0:
                s["weightValue"] = float(weight)
                s["weightUnit"] = dict(POUND_UNIT)
            if reps and (s.get("endCondition") or {}).get("conditionTypeKey") == "reps":
                s["endConditionValue"] = float(reps)
        if sets:
            group = working[0][1]
            if group is not None and group.get("numberOfIterations"):
                group["numberOfIterations"] = int(sets)
                group["endConditionValue"] = float(sets)
            else:
                result["warnings"].append(f"{key}: sets are separate steps in your Garmin workout, kept as built")
        # The plan's note (target + UP/DOWN tag) no longer applies: rewrite it, keeping "last ...".
        first, group = working[0]
        n_sets = int(sets or (group or {}).get("numberOfIterations") or len(working))
        n_reps = int(first.get("endConditionValue") or 0)
        w = _weight_lb(first) or 0.0
        last = next((p for p in (first.get("description") or "").split(" | ") if p.startswith("last ")), None)
        note = f"{n_sets}x{n_reps} @ {w:g} lb" if w > 0 else f"{n_sets}x{n_reps} BW"
        note = " | ".join([note] + ([last] if last else []) + ["edited in app"])[:NOTE_MAX_CHARS]
        for s, _ in working:
            s["description"] = note
        if weight is not None and float(weight) > 0:  # warm-ups follow the new weight
            _ramp_warmups(_warmup_steps(items), key, float(weight))
        result["edited"].append(key)

    for item in overrides.get("add") or []:
        cat, ex = item.get("category") or "", item.get("exercise") or ""
        if not cat or not ex:
            continue
        sets = max(1, min(int(item.get("sets") or 3), 12))
        reps = max(1, min(int(item.get("reps") or 10), 100))
        weight = float(item.get("weight") or 0.0)
        note = f"{sets}x{reps}" + (f" @ {weight:g} lb" if weight > 0 else " BW") + " | added in app"
        group = _new_group(workout, cat, ex, sets, reps, weight, note)
        segs = workout.get("workoutSegments") or []
        if not segs:
            result["warnings"].append("workout has no segments, could not add exercises")
            break
        segs[0].setdefault("workoutSteps", []).append(group)
        result["added"].append(f"{cat}|{ex}")

    for key, rows in (overrides.get("warmups") or {}).items():
        if rows is None or key in remove:
            continue
        if set_warmups(workout, key, clean_sets(rows)):
            result.setdefault("warmups", []).append(key)
        else:
            result["warnings"].append(f"{key}: not found in the Garmin workout, warm-ups not changed")

    _renumber(workout)
    return result


# ---------------- Order and supersets ----------------

def arrange_workout(workout: Dict[str, Any], exercises: List[Dict[str, Any]]) -> Optional[List[str]]:
    """
    The watch workout follows the order of the plan (arms last) and pairs the marked triceps + biceps
    in one repeat block. Returns the superset's keys, if one was built.
    """
    name = workout.get("workoutName") or ""
    position = {e["exercise_key"]: i for i, e in enumerate(exercises) if e.get("exercise_key")}

    def keys_of(item) -> List[str]:
        steps = _exec_steps([item])
        return [_step_key(s, name, {}) for s, _ in steps if _is_exercise(s)]

    pair = [e["exercise_key"] for e in exercises if e.get("superset")]
    built = None
    for seg in workout.get("workoutSegments") or []:
        items = seg.get("workoutSteps") or []
        ranked, last = [], -1
        for n, item in enumerate(items):
            keys = keys_of(item)
            last = min((position[k] for k in keys if k in position), default=last)  # a loose rest stays put
            ranked.append((last, n, item))
        items = [item for _, _, item in sorted(ranked, key=lambda r: (r[0], r[1]))]

        def working(key):  # the block with that exercise's working sets, alone in it
            for item in items:
                steps = [s for s, _ in _exec_steps([item]) if _is_exercise(s)]
                if (item.get("type") == "RepeatGroupDTO" and steps and set(keys_of(item)) == {key}
                        and any((s.get("stepType") or {}).get("stepTypeKey") == "interval" for s in steps)):
                    return item
            return None

        if len(pair) == 2:
            first, second = working(pair[0]), working(pair[1])
            if first is not None and second is not None:
                rests = [s for s in first["workoutSteps"] if (s.get("stepType") or {}).get("stepTypeKey") == "rest"]
                work = [s for g in (first, second) for s in g["workoutSteps"]
                        if (s.get("stepType") or {}).get("stepTypeKey") != "rest"]
                first["workoutSteps"] = work + rests[-1:]
                first["numberOfIterations"] = max(first.get("numberOfIterations") or 1, second.get("numberOfIterations") or 1)
                first["endConditionValue"] = float(first["numberOfIterations"])
                items = [i for i in items if i is not second]
                built = pair
        seg["workoutSteps"] = items
    _renumber(workout)
    return built


# ---------------- Orchestration ----------------

def _scheduled_on(client, workout_id: int, day: date) -> Optional[int]:
    """Id of an existing calendar entry of this workout on that day, if any."""
    try:
        cal = client.get_scheduled_workouts(day.year, day.month) or {}
    except Exception as e:
        logger.warning(f"Could not read Garmin calendar: {e}")
        return None
    for item in cal.get("calendarItems") or []:
        if item.get("itemType") == "workout" and str(item.get("workoutId")) == str(workout_id) and item.get("date") == day.isoformat():
            return item.get("id")
    return None


def _routine_before_removals(db: Session, workout_id: int) -> Optional[Dict[str, Any]]:
    """
    If the last successful pushes of this workout removed exercises, the routine as it was before
    the first of them (its backup). None when nothing was removed (Garmin's copy is the routine).
    """
    rows = (
        db.query(GarminWorkoutPush)
        .filter(GarminWorkoutPush.garmin_workout_id == workout_id, GarminWorkoutPush.status == "SUCCESS")
        .order_by(GarminWorkoutPush.id.desc())
        .limit(30)
        .all()
    )
    base = None
    for r in rows:
        try:
            changes = json.loads(r.changes_json or "{}")
        except ValueError:
            break
        removed = ((changes.get("auto_removed") or []) + ((changes.get("edits") or {}).get("removed") or [])
                   + (changes.get("coach_added") or []))
        if not removed or not r.backup_json:
            break
        base = r.backup_json
    return json.loads(base) if base else None


# ---------------- Combined days (two routines in one Garmin workout) ----------------

COMBO_IDS_KEY = "combo_workouts"
_NEW_WORKOUT_DROP = ("workoutId", "ownerId", "createdDate", "updatedDate", "author", "stepId")


def _combo_ids(db: Session) -> Dict[str, int]:
    row = db.get(AppMeta, COMBO_IDS_KEY)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}
    return {k: int(v) for k, v in data.items() if isinstance(data, dict) and v}


def _save_combo_id(db: Session, split: str, workout_id: int) -> None:
    data = _combo_ids(db)
    data[split] = int(workout_id)
    row = db.get(AppMeta, COMBO_IDS_KEY)
    if row is None:
        db.add(AppMeta(key=COMBO_IDS_KEY, value=json.dumps(data)))
    else:
        row.value = json.dumps(data)


def _strip_ids(node: Any) -> None:
    """A workout built from others is a new one: none of their ids."""
    if isinstance(node, dict):
        for k in _NEW_WORKOUT_DROP:
            node.pop(k, None)
        for v in node.values():
            _strip_ids(v)
    elif isinstance(node, list):
        for v in node:
            _strip_ids(v)


def _combo_routine(db: Session, client, templates: Dict[str, Dict[str, Any]], split: str, parts: List[str]) -> Dict[str, Any]:
    """
    One workout with the routine of each part, one after the other (chest, then back). Built again from the
    user's own routines every time, so changes to them show up; the Garmin workout it is saved in (made
    the first time, then updated) is the combined one, never the originals.
    """
    loaded, names = [], []
    empty = split == "extra"  # built from scratch: any routine only lends the workout's shape
    for p in (["chest"] if empty else parts):
        tpl = templates.get(p)
        if not tpl:
            return {"error": f"No Garmin workout found for '{p}'."}
        wid = int(tpl["workoutId"])
        loaded.append(_routine_before_removals(db, wid) or client.get_workout_by_id(wid))
        to_pounds(loaded[-1])  # each routine on its own: one may be labelled wrong and the other not
        names.append(tpl.get("workoutName") or p)
    base = copy.deepcopy(loaded[0])
    base["workoutName"] = "Refuerzo" if empty else " + ".join(names)[:80]
    segment = (base.get("workoutSegments") or [{}])[0]
    if empty:
        segment["workoutSteps"] = []
    for other in loaded[1:]:
        segment["workoutSteps"] = list(segment.get("workoutSteps") or []) + copy.deepcopy(
            ((other.get("workoutSegments") or [{}])[0]).get("workoutSteps") or [])
    _strip_ids(base)
    _renumber(base)
    workout_id = _combo_ids(db).get(split)
    backup = None
    if workout_id:
        try:
            backup = client.get_workout_by_id(workout_id)
        except Exception:  # deleted in Garmin Connect: it will be created again
            workout_id = None
    return {"workout": base, "workout_id": workout_id, "backup": backup or copy.deepcopy(base)}


def _send_combo(db: Session, client, split: str, workout: Dict[str, Any], workout_id: Optional[int]) -> int:
    payload = copy.deepcopy(workout)
    _strip_ids(payload)
    if workout_id:
        try:
            client.update_workout(workout_id, payload)
            return int(workout_id)
        except Exception as e:  # gone from Garmin Connect meanwhile
            logger.info(f"Update of combined workout {workout_id} failed ({e}), creating it again")
    resp = client.upload_workout(payload) or {}
    new_id = int(resp["workoutId"])
    _save_combo_id(db, split, new_id)
    return new_id


def push_session(
    db: Session,
    client,
    target_date: date,
    split: Optional[str] = None,
    dry_run: bool = False,
    overrides: Optional[Dict[str, Any]] = None,
    record: bool = True,
) -> Dict[str, Any]:
    """
    Updates the Garmin workout of the gym session planned for `target_date`
    and schedules it on that day. With split=None the week planner decides
    (nothing is sent on days without a planned gym session).
    """
    plan = get_today_plan(db, target_date)
    day = next((d for d in plan["week"] if d["date"] == target_date.isoformat()), None)
    if split is None:
        gym = (day or {}).get("gym")
        if not gym or gym["status"] != "suggested":
            return {"status": "SKIPPED", "date": target_date.isoformat(), "message": "No gym session planned for that day."}
        split = gym["split"]
    if split != plan["selected_split"]:
        plan = get_today_plan(db, target_date, split)
    session_plan = plan["plan"]
    if not session_plan or not session_plan["exercises"]:
        return {"status": "SKIPPED", "date": target_date.isoformat(), "split": split, "message": "No history for this split yet."}

    templates = find_templates(client.get_workouts(0, 100) or [])
    parts = parts_of(split)
    built = len(parts) > 1 or split == "extra"  # its own Garmin workout, not one of his routines
    if built:  # chest + back, or the refuerzo session
        routine = _combo_routine(db, client, templates, split, parts)
        if routine.get("error"):
            return {"status": "FAILED", "date": target_date.isoformat(), "split": split, "message": routine["error"]}
        workout, workout_id, backup = routine["workout"], routine["workout_id"], routine["backup"]
    else:
        tpl = templates.get(split)
        if not tpl:
            return {"status": "FAILED", "date": target_date.isoformat(), "split": split, "message": f"No Garmin workout found for '{split}'."}

        workout_id = int(tpl["workoutId"])
        workout = client.get_workout_by_id(workout_id)
        # Exercises taken out on earlier days (tired / injured / edited) must come back: start again from
        # the routine as it was before those pushes, not from the trimmed copy left in Garmin.
        original = _routine_before_removals(db, workout_id)
        if original is not None:
            workout = original
        backup = copy.deepcopy(workout)
    converted = to_pounds(workout)
    count_one_leg(workout)
    load = session_plan.get("load_context") or {}
    desc = f"Auto plan for {target_date.isoformat()}"
    if load.get("notes"):
        desc += f" - {load['label']}: {', '.join(load['notes'])}"
    # exercises the user dropped from this day for good (routine_rules) leave first: otherwise a
    # superset they shared would keep the partner from changing its number of sets
    from ..workouts.routine_rules import excluded_for

    # for good (his rules), plus what a combined day leaves out so it is one session and not two
    dropped = excluded_for(db, split) + list(session_plan.get("left_out") or [])
    removed = apply_overrides(workout, {"remove": dropped}).get("removed", []) if dropped else []
    summary = apply_plan(workout, session_plan["exercises"], desc)
    # what the coach added (refuerzo, rotation, what was left out) is not in the routine yet
    to_add = [e for e in session_plan["exercises"] if e.get("added") and e["suggestion"].get("action") != "SKIP"]
    if to_add:
        items = []
        for e in to_add:
            sug = e["suggestion"]
            items.append({"category": e.get("category"), "exercise": e["exercise_key"], "sets": sug.get("suggested_sets") or 3,
                          "reps": _top_reps(sug.get("suggested_reps")) or 10, "weight": sug.get("suggested_weight") or 0})
        summary["coach_added"] = apply_overrides(workout, {"add": items}).get("added", [])
    # exercises the plan skips today (very tired / injury) are taken out of the watch workout
    auto_skip = [e["exercise_key"] for e in session_plan["exercises"]
                 if e["suggestion"].get("action") == "SKIP" and e.get("exercise_key")]
    if auto_skip:
        removed += apply_overrides(workout, {"remove": auto_skip}).get("removed", [])
    if removed:
        summary["auto_removed"] = removed
        workout["description"] = (desc + f" - skipped today: {len(removed)}")[:500]
    # warm-ups the user set up in the app (a choice sent right now wins; null = back to automatic)
    chosen = (overrides or {}).get("warmups") or {}
    rules = rules_for(db, split)
    working = _working_weights(workout)
    for key, rule in rules.items():
        if key not in chosen:
            set_warmups(workout, key, sets_for_today(rule, working.get(key) or 0.0))
    if overrides:
        summary["edits"] = apply_overrides(workout, overrides)
        desc += " (edited in app)"
        workout["description"] = desc[:500]

    log = GarminWorkoutPush(
        target_date=target_date,
        split=split,
        garmin_workout_id=workout_id or 0,
        workout_name=workout.get("workoutName"),
        changes_json=json.dumps(summary, ensure_ascii=False),
        backup_json=json.dumps(backup, ensure_ascii=False),
    )
    result = {
        "date": target_date.isoformat(),
        "split": split,
        "workout_id": workout_id,
        "workout_name": workout.get("workoutName"),
        "converted_to_lb": converted,
        "load_context": load,
        **summary,
    }

    superset = arrange_workout(workout, session_plan["exercises"])
    if superset:
        result["superset"] = superset
    result["warmups"] = warmups_of(workout)
    result["custom_warmups"] = sorted(k for k in rules if k not in chosen)
    final_working = _working_weights(workout)

    if dry_run and not record:  # a preview for the editor: nothing is written anywhere
        return {"status": "DRY_RUN", **result}

    if dry_run:
        log.status = "DRY_RUN"
        log.backup_json = None
        db.add(log)
        db.commit()
        return {"status": "DRY_RUN", **result}

    try:
        if built:
            workout_id = _send_combo(db, client, split, workout, workout_id)
            log.garmin_workout_id = workout_id
            result["workout_id"] = workout_id
        else:
            client.update_workout(workout_id, workout)

        # One auto-scheduled workout per day: drop the ones this app put there before for another workout.
        previous = (
            db.query(GarminWorkoutPush)
            .filter(GarminWorkoutPush.target_date == target_date, GarminWorkoutPush.status == "SUCCESS")
            .filter(GarminWorkoutPush.scheduled_workout_id.isnot(None))
            .all()
        )
        for p in previous:
            if p.garmin_workout_id != workout_id:
                try:
                    client.unschedule_workout(p.scheduled_workout_id)
                except Exception as e:
                    logger.warning(f"Could not unschedule {p.scheduled_workout_id}: {e}")
                p.scheduled_workout_id = None

        scheduled_id = _scheduled_on(client, workout_id, target_date)
        if scheduled_id is None:
            resp = client.schedule_workout(workout_id, target_date.isoformat()) or {}
            scheduled_id = resp.get("workoutScheduleId") or resp.get("id")
        log.scheduled_workout_id = scheduled_id
        log.status = "SUCCESS"
        log.message = f"Updated '{workout.get('workoutName')}' and scheduled it for {target_date.isoformat()}."
        result["scheduled_workout_id"] = scheduled_id
    except Exception as e:
        log.status = "FAILED"
        log.message = str(e)
        db.add(log)
        db.commit()
        logger.error(f"Garmin workout push failed: {e}", exc_info=True)
        return {"status": "FAILED", "message": str(e), **result}

    db.add(log)
    db.commit()
    owner = {e["exercise_key"]: e.get("part") or parts[0] for e in session_plan["exercises"] if e.get("exercise_key")}
    for part in parts or [split]:  # warm-ups the user chose are remembered under the split each exercise belongs to
        save_rules(db, part, {k: v for k, v in chosen.items() if owner.get(k, parts[0] if parts else split) == part}, final_working)
    return {"status": "SUCCESS", "message": log.message, "push_id": log.id, **result}


def unschedule_day(db: Session, client, day: date) -> int:
    """Takes the gym workouts this app scheduled on `day` off the Garmin calendar (the workouts stay)."""
    from ..running.sessions import _ignore_missing

    n = 0
    for p in (db.query(GarminWorkoutPush)
              .filter(GarminWorkoutPush.target_date == day, GarminWorkoutPush.scheduled_workout_id.isnot(None)).all()):
        _ignore_missing(client.unschedule_workout, p.scheduled_workout_id)  # he may have removed it himself
        p.scheduled_workout_id = None
        n += 1
    db.commit()
    return n


def restore_push(db: Session, client, push_id: int) -> Dict[str, Any]:
    """Puts a Garmin workout back exactly as it was before a given push."""
    log = db.get(GarminWorkoutPush, push_id)
    if not log or not log.backup_json:
        raise ValueError("Push not found or it has no backup.")
    client.update_workout(log.garmin_workout_id, json.loads(log.backup_json))
    return {"status": "RESTORED", "workout_id": log.garmin_workout_id, "workout_name": log.workout_name}


def push_to_dict(p: GarminWorkoutPush) -> Dict[str, Any]:
    return {
        "id": p.id,
        "created_at": p.created_at.isoformat() + "Z" if p.created_at else None,
        "date": p.target_date.isoformat(),
        "split": p.split,
        "workout_id": p.garmin_workout_id,
        "workout_name": p.workout_name,
        "status": p.status,
        "message": p.message,
        "scheduled": p.scheduled_workout_id is not None,
        "has_backup": bool(p.backup_json),
        "summary": json.loads(p.changes_json) if p.changes_json else None,
    }
