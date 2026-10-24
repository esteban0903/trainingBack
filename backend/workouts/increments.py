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
