"""
Set Classification & Exercise Aggregates
========================================
Garmin's exerciseSets API only returns setType ACTIVE / REST: warm-up sets are
recorded as normal ACTIVE sets (marking a set as warm-up on the watch does not
reach the API). So warm-ups are detected here:

  * Leading sets (before the first working set) whose weight is clearly below
    the session's top weight (< 80%) AND that ramp up (strictly increasing
    weight, or a single light set) are warm-ups.
      44 -> 66 -> 94.8 -> 145.5 x4       => first 3 are warm-ups
      150 -> 189.5 -> 249 x3             => first 2 are warm-ups
      99.2 x4 -> 139 x3                  => NOT warm-ups (flat block, real work)
      0 -> 90 -> 230 x4 (leg press sled)  => first 2 are warm-ups
      0 -> 0 -> 44 x2                     => NOT warm-ups (assisted machine)
  * A set explicitly typed WARMUP by Garmin (or toggled by the user) is
    always respected; user toggles are never overwritten by auto-detection.

All aggregates (volume, best weight, reps, set count) only use working sets.
"""

from typing import List, Optional, Sequence, Tuple

WARMUP_RATIO = 0.8
WARMUP_TYPES = ("WARMUP", "WARM_UP", "WARMUP_SET")


def detect_warmup_flags(sets: Sequence[Tuple[float, int]]) -> List[bool]:
    """sets: ordered list of (weight, reps). Returns a warm-up flag per set."""
    flags = [False] * len(sets)
    weights = [float(w or 0.0) for w, _ in sets]
    if len(sets) < 2:
        return flags
    top = max(weights)
    if top <= 0:
        return flags

    lead: List[int] = []
    for i, w in enumerate(weights):
        if 0 <= w < WARMUP_RATIO * top:
            lead.append(i)
        else:
            break

    if not lead or len(lead) >= len(sets):
        return flags  # need at least one working set after the warm-ups

    lead_w = [weights[i] for i in lead]
    if len(lead_w) == 1:
        # one light set before the work; an unloaded single set (0) is ambiguous
        # (bodyweight vs assisted machine), so it is not flagged.
        ramps_up = lead_w[0] > 0
    else:
        ramps_up = all(lead_w[i] < lead_w[i + 1] for i in range(len(lead_w) - 1))
    if not ramps_up:
        return flags

    for i in lead:
        flags[i] = True
    return flags


def is_warmup(set_obj) -> bool:
    return (set_obj.set_type or "").upper() in WARMUP_TYPES


def working_sets(sets) -> list:
    return [s for s in sets if not is_warmup(s) and (s.set_type or "ACTIVE").upper() != "REST"]


def apply_auto_warmups(strength_exercise) -> int:
    """
    Re-runs warm-up detection on one StrengthExercise. Sets manually toggled
    by the user (or typed WARMUP by Garmin) keep their type.
    Returns the number of sets flagged as warm-up.
    """
    ordered = sorted(strength_exercise.sets, key=lambda s: s.set_order or 0)
    locked = [(s.set_type_source or "").upper() in ("USER", "GARMIN") for s in ordered]
    flags = detect_warmup_flags([(s.weight_kg or 0.0, s.reps or 0) for s in ordered])
    count = 0
    for s, flag, is_locked in zip(ordered, flags, locked):
        if is_locked:
            count += 1 if is_warmup(s) else 0
            continue
        s.set_type = "WARMUP" if flag else "ACTIVE"
        s.set_type_source = "AUTO" if flag else None
        count += 1 if flag else 0
    return count


def recompute_exercise_aggregates(strength_exercise) -> None:
    """
    best weight = heaviest working set
    max reps    = most reps achieved AT that best weight (not a light set)
    volume      = sum(weight x reps) of working sets
    """
    work = working_sets(strength_exercise.sets)
    if not work:
        # Everything flagged as warm-up: fall back to all sets so nothing disappears.
        work = [s for s in strength_exercise.sets if (s.set_type or "").upper() != "REST"]
    best_w = max((s.weight_kg or 0.0) for s in work) if work else 0.0
    reps_at_best = [s.reps or 0 for s in work if (s.weight_kg or 0.0) == best_w]
    strength_exercise.best_weight_kg = best_w
    strength_exercise.max_reps = max(reps_at_best) if reps_at_best else 0
    strength_exercise.total_volume_kg = round(sum((s.weight_kg or 0.0) * (s.reps or 0) for s in work), 1)
    strength_exercise.total_active_sets = len(work)


def recompute_workout_aggregates(workout) -> None:
    exercises = list(workout.exercises)
    workout.total_volume_kg = round(sum(e.total_volume_kg or 0.0 for e in exercises), 1)
    workout.total_sets_count = sum(e.total_active_sets or 0 for e in exercises)
    workout.exercise_count = len(exercises)


def set_signature(strength_exercise) -> Tuple[List[float], List[int]]:
    """Working weights and reps lists, in order (handy for comparisons/UI)."""
    work = sorted(working_sets(strength_exercise.sets), key=lambda s: s.set_order or 0)
    return _without_empty_sets(work)


def _without_empty_sets(work) -> Tuple[List[float], List[int]]:
    """
    A set logged with 0 reps among real ones is a watch slip, not work:
      * at the top weight and followed by another top set: the reps were not counted,
        it takes the next set's reps (250x0, 250x12 => 12, 12);
      * anywhere else: a false start, dropped. The warm-ups that came after it are then
        leading sets again (250x0, 130x8, 190x10, 250x12 x4 => four working sets).
    """
    weights = [float(s.weight_kg or 0.0) for s in work]
    reps = [int(s.reps or 0) for s in work]
    if all(r > 0 for r in reps) or not any(r > 0 for r in reps):
        return weights, reps
    top = max(w for w, r in zip(weights, reps) if r > 0)
    for i in range(len(reps) - 2, -1, -1):
        if reps[i] == 0 and weights[i] == top and weights[i + 1] == top:
            reps[i] = reps[i + 1]
    done = [(w, r, s) for w, r, s in zip(weights, reps, work) if r > 0]
    flags = detect_warmup_flags([(w, r) for w, r, _ in done])
    kept = [(w, r) for (w, r, s), warm in zip(done, flags)
            if not warm or (s.set_type_source or "").upper() == "USER"]
    return [w for w, _ in kept], [r for _, r in kept]
