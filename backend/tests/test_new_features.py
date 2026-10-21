"""Warm-up detection, workout naming, migrations and today's plan."""

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from backend.activities.parser import parse_activity_summary, parse_strength_workout
from backend.analytics.plan import get_today_plan
from backend.database.migrations import ensure_schema
from backend.database.models import Activity, Base, StrengthWorkout
from backend.workouts.naming import resolve_activity_naming
from backend.workouts.sets import detect_warmup_flags


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    yield db
    db.close()


@pytest.mark.parametrize(
    "sets, expected",
    [
        ([(44, 10), (66, 10), (94.8, 10), (145.5, 6), (145.5, 6)], [True, True, True, False, False]),
        ([(150, 12), (189.5, 12), (249, 12), (249, 12)], [True, True, False, False]),
        ([(0, 12), (90, 12), (230, 12), (230, 12)], [True, True, False, False]),
        ([(99.2, 10), (99.2, 12), (139, 8), (139, 8)], [False, False, False, False]),  # flat block = real work
        ([(0, 5), (0, 4), (44, 7), (44, 6)], [False, False, False, False]),  # assisted pull-ups
        ([(100, 10), (100, 10), (100, 8)], [False, False, False]),
        ([(130, 8), (130, 7), (120, 6)], [False, False, False]),  # drop at the end is not a warm-up
        ([(40, 12)], [False]),
    ],
)
def test_detect_warmup_flags(sets, expected):
    assert detect_warmup_flags(sets) == expected


def test_parser_excludes_warmups_from_aggregates(test_db):
    act = Activity(garmin_activity_id=1, activity_name="Chest & Triceps", original_name="Pecho + triceps",
                   activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 9, 21, 18, 0))
    test_db.add(act)
    test_db.flush()
    lb = 453.59237

    def s(w, r):
        return {"setType": "ACTIVE", "exercises": [{"name": "BARBELL_BENCH_PRESS", "category": "BENCH_PRESS"}],
                "repetitionCount": r, "weight": w * lb, "duration": 30.0}

    raw = {"exerciseSets": [s(40, 12), s(60, 10), s(90, 8), s(130, 8), s(130, 7), s(130, 5)]}
    workout = parse_strength_workout(test_db, act, raw)
    test_db.add(workout)
    test_db.commit()

    se = test_db.query(StrengthWorkout).first().exercises[0]
    assert [x.set_type for x in se.sets] == ["WARMUP"] * 3 + ["ACTIVE"] * 3
    assert se.best_weight_kg == 130.0
    assert se.max_reps == 8
    assert se.total_active_sets == 3
    assert se.total_volume_kg == 130.0 * 20


def test_naming():
    assert resolve_activity_naming("Pecho + triceps", "STRENGTH_TRAINING") == ("Chest & Triceps", "chest")
    assert resolve_activity_naming("Pierna ( fuerza)", "STRENGTH_TRAINING") == ("Leg Day", "legs")
    assert resolve_activity_naming("Glúteo", "STRENGTH_TRAINING") == ("Glute Day", "glutes")
    assert resolve_activity_naming("Hombro + deltoides", "STRENGTH_TRAINING") == ("Shoulders & Arms", "shoulders")
    assert resolve_activity_naming("Espalda", "STRENGTH_TRAINING") == ("Back & Biceps", "back")
    assert resolve_activity_naming("Strength", "STRENGTH_TRAINING",
                                   exercises=[("Leg Press", "Legs"), ("Leg Curl", "Legs")]) == ("Leg Day", "legs")
    assert resolve_activity_naming("Bogotá, D.C. - 6x400", "RUNNING", "running") == ("Intervals 6×400", "run")
    assert resolve_activity_naming("Bogotá, D.C. - Pre carrera", "RUNNING", "running") == ("Pre-Race Shakeout", "run")
    summary = parse_activity_summary({"activityId": 5, "activityName": "Gluteo",
                                      "activityType": {"typeKey": "strength_training"},
                                      "startTimeLocal": "2026-09-24 18:00:00"})
    assert summary["activity_name"] == "Glute Day"
    assert summary["original_name"] == "Gluteo"
    assert summary["workout_split"] == "glutes"


def test_ensure_schema_adds_columns_to_old_database(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:  # an "old" activities table without the new columns
        conn.execute(text(
            "CREATE TABLE activities (id INTEGER PRIMARY KEY, garmin_activity_id BIGINT, activity_name VARCHAR(255), "
            "activity_type VARCHAR(50), raw_type_key VARCHAR(50), start_time_local DATETIME, start_time_gmt DATETIME, "
            "duration_seconds FLOAT, elapsed_duration_seconds FLOAT, moving_duration_seconds FLOAT, calories INTEGER, "
            "average_hr INTEGER, max_hr INTEGER, created_at DATETIME, updated_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO activities (id, garmin_activity_id, activity_name, activity_type, start_time_local, duration_seconds) "
            "VALUES (1, 77, 'Pecho + triceps', 'STRENGTH_TRAINING', '2026-09-21 18:00:00', 3600)"
        ))
    Session = sessionmaker(bind=engine)
    ensure_schema(engine, Session)
    ensure_schema(engine, Session)  # idempotent
    cols = {c["name"] for c in inspect(engine).get_columns("activities")}
    assert {"original_name", "workout_split"} <= cols
    db = Session()
    act = db.get(Activity, 1)
    assert act.activity_name == "Chest & Triceps"
    assert act.original_name == "Pecho + triceps"
    assert act.workout_split == "chest"
    db.close()


def _gym(db, gid, name, split, when):
    a = Activity(garmin_activity_id=gid, activity_name=name, original_name=name, workout_split=split,
                 activity_type="STRENGTH_TRAINING", start_time_local=when)
    db.add(a)
    db.flush()
    db.add(StrengthWorkout(activity_id=a.id))
    return a


def test_today_plan_rotation_skips_done_and_carries_over(test_db):
    # Last week: full rotation Mon-Fri
    for i, sp in enumerate(["chest", "legs", "back", "glutes", "shoulders"]):
        _gym(test_db, 10 + i, sp, sp, datetime(2026, 9, 14 + i, 18))
    test_db.commit()

    # Tuesday of the new week, Monday skipped -> still chest
    plan = get_today_plan(test_db, date(2026, 9, 22))
    assert plan["rotation"] == ["chest", "legs", "back", "glutes", "shoulders"]
    assert plan["suggested_split"] == "chest"
    assert plan["done_count"] == 0

    # Chest done on Tuesday -> Wednesday suggests legs
    _gym(test_db, 30, "chest", "chest", datetime(2026, 9, 22, 18))
    test_db.commit()
    plan = get_today_plan(test_db, date(2026, 9, 23))
    assert plan["suggested_split"] == "legs"
    assert plan["done_count"] == 1
    # User can still pick any split
    plan = get_today_plan(test_db, date(2026, 9, 23), split="shoulders")
    assert plan["selected_split"] == "shoulders"
    assert plan["plan"]["reference_session"]["date"] == "2026-09-18"
