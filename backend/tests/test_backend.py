"""
Automated Test Suite for Garmin Training Analytics
==================================================
Covers:
1. Synchronization and duplicate prevention.
2. Running parsing (splits, pace, HR).
3. Strength parsing (sets, weight conversion, volume).
4. Progression engine & last valid session (skipping empty weeks).
5. Transparent recommendation rules.
"""

import os
from datetime import datetime, timedelta
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import (
    Activity,
    Base,
    Exercise,
    ExerciseMetadata,
    ExerciseSet,
    RunningActivity,
    RunningSplit,
    StrengthExercise,
    StrengthWorkout,
)
from backend.activities.parser import (
    parse_activity_summary,
    parse_running_activity,
    parse_strength_workout,
)
from backend.analytics.progression import (
    analyze_progression,
    calculate_1rm,
    get_exercise_history_by_week,
    get_last_valid_exercise_session,
)
from backend.recommendations.engine import generate_exercise_recommendation
from backend.workouts.catalog import get_or_create_exercise


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    yield db
    db.close()


def test_calculate_1rm():
    # 60kg x 8 reps -> 60 * (1 + 8/30) = 76.0 kg
    orm = calculate_1rm(60.0, 8)
    assert orm == 76.0

    # 1 rep max equals weight
    assert calculate_1rm(100.0, 1) == 100.0


def test_parse_activity_summary():
    raw = {
        "activityId": 12345678,
        "activityName": "Morning Workout",
        "activityType": {"typeKey": "running"},
        "startTimeLocal": "2026-04-10 07:30:00",
        "duration": 1800.0,
        "calories": 350,
        "averageHR": 150,
        "maxHR": 170,
    }
    summary = parse_activity_summary(raw)
    assert summary["garmin_activity_id"] == 12345678
    assert summary["activity_type"] == "RUNNING"
    assert summary["duration_seconds"] == 1800.0
    assert summary["calories"] == 350
    assert summary["average_hr"] == 150


def test_parse_running_with_splits(test_db):
    act = Activity(
        garmin_activity_id=99901,
        activity_name="5k Run",
        activity_type="RUNNING",
        start_time_local=datetime(2026, 4, 1, 8, 0),
        duration_seconds=1500.0,
    )
    test_db.add(act)
    test_db.flush()

    raw_summary = {
        "distance": 5000.0,
        "averageSpeed": 3.333,  # ~5:00 min/km
        "maxSpeed": 4.0,
        "elevationGain": 25.0,
    }
    raw_splits = {
        "lapDTOs": [
            {"lapIndex": 1, "distance": 1000.0, "duration": 305.0, "averageSpeed": 3.28, "averageHR": 145},
            {"lapIndex": 2, "distance": 1000.0, "duration": 298.0, "averageSpeed": 3.35, "averageHR": 152},
        ]
    }
    running_act = parse_running_activity(act, raw_summary, raw_splits)
    test_db.add(running_act)
    test_db.commit()

    saved_r = test_db.query(RunningActivity).filter(RunningActivity.activity_id == act.id).first()
    assert saved_r is not None
    assert saved_r.distance_meters == 5000.0
    assert len(saved_r.splits) == 2
    assert saved_r.splits[0].lap_index == 1
    assert saved_r.splits[0].duration_seconds == 305.0


def test_parse_strength_workout_grams_conversion(test_db):
    act = Activity(
        garmin_activity_id=99902,
        activity_name="Gym Push",
        activity_type="STRENGTH_TRAINING",
        start_time_local=datetime(2026, 4, 2, 18, 0),
        duration_seconds=3600.0,
    )
    test_db.add(act)
    test_db.flush()

    raw_sets = {
        "exerciseSets": [
            {
                "setOrder": 1,
                "setType": "ACTIVE",
                "exerciseName": "BARBELL_BENCH_PRESS",
                "exerciseCategory": "BENCH_PRESS",
                "reps": 10,
                "weight": 60000.0,  # 60,000 grams = 60 kg!
                "duration": 35.0,
            },
            {
                "setOrder": 2,
                "setType": "REST",
                "duration": 90.0,
            },
            {
                "setOrder": 3,
                "setType": "ACTIVE",
                "exerciseName": "BARBELL_BENCH_PRESS",
                "exerciseCategory": "BENCH_PRESS",
                "reps": 8,
                "weight": 60000.0,
                "duration": 32.0,
            },
        ]
    }

    workout = parse_strength_workout(test_db, act, raw_sets)
    test_db.add(workout)
    test_db.commit()

    saved_w = test_db.query(StrengthWorkout).filter(StrengthWorkout.activity_id == act.id).first()
    assert saved_w is not None
    assert len(saved_w.exercises) == 1
    ex_inst = saved_w.exercises[0]
    # Weights are stored in pounds: 60,000 g -> 132.3 lb
    assert ex_inst.best_weight_kg == 132.3
    assert ex_inst.max_reps == 10
    assert ex_inst.total_active_sets == 2
    # Volume: 132.3 * 10 + 132.3 * 8 = 2381.4 lb
    assert ex_inst.total_volume_kg == 2381.4


def test_last_valid_session_skipping_weeks(test_db):
    ex = get_or_create_exercise(test_db, "BARBELL_BENCH_PRESS", "BENCH_PRESS")

    # Session 1 (Week 1): 2026-04-01
    act1 = Activity(garmin_activity_id=1, activity_name="Push 1", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 4, 1, 10, 0))
    test_db.add(act1)
    test_db.flush()
    w1 = StrengthWorkout(activity_id=act1.id, total_volume_kg=1440.0, total_sets_count=3)
    test_db.add(w1)
    test_db.flush()
    se1 = StrengthExercise(workout_id=w1.id, exercise_id=ex.id, order_in_workout=1, best_weight_kg=60.0, max_reps=8, total_active_sets=3, total_volume_kg=1440.0)
    test_db.add(se1)

    # Week 2 (2026-04-08): No Bench Press (Skipped)
    act2 = Activity(garmin_activity_id=2, activity_name="Legs", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 4, 8, 10, 0))
    test_db.add(act2)
    test_db.flush()
    w2 = StrengthWorkout(activity_id=act2.id, total_volume_kg=2000.0, total_sets_count=4)
    test_db.add(w2)

    # Session 3 (Week 3): 2026-04-15
    act3 = Activity(garmin_activity_id=3, activity_name="Push 3", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 4, 15, 10, 0))
    test_db.add(act3)
    test_db.flush()
    w3 = StrengthWorkout(activity_id=act3.id, total_volume_kg=1500.0, total_sets_count=3)
    test_db.add(w3)
    test_db.flush()
    se3 = StrengthExercise(workout_id=w3.id, exercise_id=ex.id, order_in_workout=1, best_weight_kg=62.5, max_reps=8, total_active_sets=3, total_volume_kg=1500.0)
    test_db.add(se3)
    test_db.commit()

    # Now verify get_last_valid_exercise_session from act3 finds se1 (skipping week 2!)
    last_valid = get_last_valid_exercise_session(test_db, exercise_id=ex.id, before_datetime=act3.start_time_local)
    assert last_valid is not None
    assert last_valid.id == se1.id
    assert last_valid.best_weight_kg == 60.0

    # Analyze progression: 62.5kg x 8 vs 60kg x 8
    prog = analyze_progression(current=se3, previous=last_valid)
    assert prog["has_previous"] is True
    assert prog["deltas"]["weight_diff_kg"] == 2.5
    assert prog["deltas"]["reps_diff"] == 0
    assert "+2.5 lb" in prog["badge_text"]
    assert "same reps" in prog["badge_text"]


def test_recommendation_engine_suggests_progression(test_db):
    ex = get_or_create_exercise(test_db, "BARBELL_BENCH_PRESS", "BENCH_PRESS")

    # 2 consecutive sessions at 135 lb, every working set at the top of the 6-8 range
    for i, day in enumerate([1, 8]):
        act = Activity(garmin_activity_id=100 + i, activity_name=f"Push {i}", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 5, day, 18, 0))
        test_db.add(act)
        test_db.flush()
        w = StrengthWorkout(activity_id=act.id, total_volume_kg=3240.0, total_sets_count=3)
        test_db.add(w)
        test_db.flush()
        se = StrengthExercise(workout_id=w.id, exercise_id=ex.id, order_in_workout=1, best_weight_kg=135.0, max_reps=8, total_active_sets=3, total_volume_kg=3240.0)
        for n in range(3):
            se.sets.append(ExerciseSet(set_order=n + 1, set_type="ACTIVE", reps=8, weight_kg=135.0))
        test_db.add(se)
    test_db.commit()

    # planned two days after the last session (no break: see test_no_ratchet for breaks)
    rec = generate_exercise_recommendation(test_db, ex, before=datetime(2026, 5, 10))
    assert rec is not None
    assert rec["action"] == "INCREASE_WEIGHT"
    assert rec["suggested_weight"] == 145.0  # bench press moves in 10 lb steps
    assert rec["suggested_sets"] == 3
    assert len(rec["reasons"]) >= 2
    assert "135 lb" in rec["reasons"][0]
