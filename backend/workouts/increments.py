"""
Weight Increments per Exercise
==============================
How much the weight goes up when an exercise is ready to progress (lb).
Most exercises move in 5 lb steps; the big barbell / plate-loaded lifts
listed here move in 10 lb steps. Keys are the clean internal exercise keys
(Exercise.name, see workouts/rules.py).
"""

DEFAULT_INCREMENT_LB = 5.0

TEN_LB_EXERCISES = {
    "BARBELL_BENCH_PRESS",   # chest: bench press
    "BARBELL_SIFF_SQUAT",    # legs: barbell back squat (5 lb per side)
    "BARBELL_DEADLIFT",      # back/legs: barbell deadlift (5 lb per side)
    "SINGLE_ARM_CABLE_ROW",  # back
    "LEG_PRESS",             # legs
    "GLUTE_BRIDGE",          # glutes: hip thrust
    "MILITARY_PRESS",        # shoulders
}


def weight_increment(exercise_key: str) -> float:
    return 10.0 if (exercise_key or "").upper() in TEN_LB_EXERCISES else DEFAULT_INCREMENT_LB


# Barbell lifts can't go below the empty Olympic bar (45 lb).
BAR_LB = 45.0
MIN_WEIGHT_LB = {
    "BARBELL_BENCH_PRESS": BAR_LB,
    "BARBELL_SIFF_SQUAT": BAR_LB,        # barbell back squat
    "BARBELL_DEADLIFT": BAR_LB,
    "DUMBBELL_REVERSE_LUNGE_TO_HIGH_KNEE_AND_PRESS": BAR_LB,  # lunges done with the bar
    "GLUTE_BRIDGE": BAR_LB,              # barbell hip thrust
}


def min_weight(exercise_key: str) -> float:
    return MIN_WEIGHT_LB.get((exercise_key or "").upper(), 0.0)


def step_drop(weight: float, pct: float, inc: float) -> float:
    """
    A cut of about `pct` of `weight`, in whole steps of the exercise's increment (5 or 10 lb),
    at least one step. E.g. 250 lb, 10%, 10 lb steps -> 25 lb -> 3 steps -> 30 lb.
    """
    if weight <= 0 or inc <= 0:
        return 0.0
    steps = max(1, int(weight * pct / inc + 0.5))
    return steps * inc
