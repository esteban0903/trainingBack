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


def _last_week_full_rotation(db):
    for i, sp in enumerate(["chest", "legs", "back", "glutes", "shoulders"]):
        _gym(db, 10 + i, sp, sp, datetime(2026, 9, 14 + i, 18))
    db.commit()


def test_today_plan_rotation_advances_with_the_days(test_db):
    _last_week_full_rotation(test_db)  # last trained: shoulders on Fri 2026-09-18

    # Monday after the full week -> chest
    plan = get_today_plan(test_db, date(2026, 9, 21))
    assert plan["rotation"] == ["chest", "legs", "back", "glutes", "shoulders"]
    assert plan["suggested_split"] == "chest"

    # Monday's chest skipped -> Tuesday moves on to legs, Wednesday to back
    assert get_today_plan(test_db, date(2026, 9, 22))["suggested_split"] == "legs"
    assert get_today_plan(test_db, date(2026, 9, 23))["suggested_split"] == "back"
    assert get_today_plan(test_db, date(2026, 9, 22))["done_count"] == 0

    # Chest done on Tuesday by choice -> the rotation restarts from it: Wednesday legs
    _gym(test_db, 30, "chest", "chest", datetime(2026, 9, 22, 18))
    test_db.commit()
    plan = get_today_plan(test_db, date(2026, 9, 23))
    assert plan["suggested_split"] == "legs"
    assert plan["done_count"] == 1
    # The week view follows the same cycle for the days left
    gym_by_day = {d["date"]: (d["gym"] or {}).get("split") for d in plan["week"]}
    assert gym_by_day["2026-09-22"] == "chest"
    assert gym_by_day["2026-09-23"] == "legs"
    assert gym_by_day["2026-09-24"] == "back"
    assert gym_by_day["2026-09-25"] == "glutes"
    # The user can still pick any split
    plan = get_today_plan(test_db, date(2026, 9, 23), split="shoulders")
    assert plan["selected_split"] == "shoulders"
    assert plan["plan"]["reference_session"]["date"] == "2026-09-18"


def test_today_plan_rotation_skipped_day_and_restart(test_db):
    _last_week_full_rotation(test_db)
    _gym(test_db, 30, "chest", "chest", datetime(2026, 9, 21, 18))  # Mon chest
    test_db.commit()
    # Tuesday legs skipped -> Wednesday suggests back
    assert get_today_plan(test_db, date(2026, 9, 22))["suggested_split"] == "legs"
    assert get_today_plan(test_db, date(2026, 9, 23))["suggested_split"] == "back"
    # ...but legs is done on Wednesday instead -> Thursday suggests back
    _gym(test_db, 31, "legs", "legs", datetime(2026, 9, 23, 18))
    test_db.commit()
    assert get_today_plan(test_db, date(2026, 9, 24))["suggested_split"] == "back"
    # Trained today: what is suggested is the next one
    assert get_today_plan(test_db, date(2026, 9, 23))["suggested_split"] == "back"


def test_today_plan_rotation_weekend_points_to_monday(test_db):
    _last_week_full_rotation(test_db)  # last: shoulders on Fri
    assert get_today_plan(test_db, date(2026, 9, 19))["suggested_split"] == "chest"  # Saturday
    assert get_today_plan(test_db, date(2026, 9, 20))["suggested_split"] == "chest"  # Sunday
    assert get_today_plan(test_db, date(2026, 9, 21))["suggested_split"] == "chest"  # Monday


def test_manual_templates_group_repeated_sessions(test_db):
    from backend.analytics.manual import manual_templates
    from backend.database.models import ManualSession

    test_db.add_all([
        ManualSession(session_date=date(2026, 10, 20), category="therapy", title="Terapia 1", description="Banda", photo_data="data:image/jpeg;base64,AAA"),
        ManualSession(session_date=date(2026, 10, 22), category="therapy", title="terapia 1 ", description="Banda x3"),
        ManualSession(session_date=date(2026, 10, 21), category="mobility", title="Cadera"),
    ])
    test_db.commit()

    templates = manual_templates(test_db)
    assert len(templates) == 2
    t1 = next(t for t in templates if t["category"] == "therapy")
    assert t1["times_used"] == 2
    assert t1["last_date"] == "2026-10-22"          # most recent copy wins the text
    assert t1["description"] == "Banda x3"
    assert t1["photo_from"] is not None              # newest session that has a photo
    assert "photo_data" not in t1                    # never ship the image in the list
    assert next(t for t in templates if t["category"] == "mobility")["photo_from"] is None


def test_manual_photo_is_stored_once_and_shared(test_db):
    from backend.analytics.manual import optimize_photos, photo_ref_of, prune_photos, store_photo, to_full_dict
    from backend.database.models import ManualPhoto, ManualSession

    img = "data:image/webp;base64,QUJD"
    a = ManualSession(session_date=date(2026, 10, 20), category="therapy", title="T1", photo_id=store_photo(test_db, img))
    test_db.add(a)
    test_db.flush()
    # re-using it (copy_photo_from) and uploading the very same image both land on one row
    b = ManualSession(session_date=date(2026, 10, 22), category="therapy", title="T1", photo_id=photo_ref_of(test_db, a.id))
    c = ManualSession(session_date=date(2026, 10, 24), category="therapy", title="T1", photo_id=store_photo(test_db, img))
    test_db.add_all([b, c])
    test_db.commit()
    assert test_db.query(ManualPhoto).count() == 1
    assert to_full_dict(c)["photo_data"] == img

    test_db.delete(a)
    test_db.delete(b)
    test_db.flush()
    assert prune_photos(test_db) == 0          # c still uses it
    test_db.delete(c)
    test_db.flush()
    assert prune_photos(test_db) == 1          # nobody left: the photo goes too

    # legacy inline photos move into the shared table, duplicates collapse
    test_db.add_all([
        ManualSession(session_date=date(2026, 10, 1), category="therapy", title="Old", photo_data=img),
        ManualSession(session_date=date(2026, 10, 3), category="therapy", title="Old", photo_data=img),
    ])
    test_db.commit()
    res = optimize_photos(test_db)
    assert res["moved"] == 2 and res["unique_photos"] == 1


def test_manual_template_pin_and_rename(test_db):
    from backend.analytics.manual import manual_templates, rename_template, set_template_pinned
    from backend.database.models import ManualSession

    test_db.add_all([
        ManualSession(session_date=date(2026, 10, 20), category="therapy", title="Terapia 1"),
        ManualSession(session_date=date(2026, 10, 22), category="therapy", title="Terapia 1"),
        ManualSession(session_date=date(2026, 10, 28), category="mobility", title="Cadera"),
    ])
    test_db.commit()
    assert [t["title"] for t in manual_templates(test_db)] == ["Cadera", "Terapia 1"]   # newest first

    set_template_pinned(test_db, "therapy", "Terapia 1", True)
    test_db.commit()
    assert [t["title"] for t in manual_templates(test_db)] == ["Terapia 1", "Cadera"]   # pinned first

    assert rename_template(test_db, "therapy", "Terapia 1", "Rodilla A") == 2
    test_db.commit()
    names = manual_templates(test_db)
    assert names[0]["title"] == "Rodilla A" and names[0]["pinned"] and names[0]["times_used"] == 2


def test_rotation_order_is_configurable(test_db):
    from backend.analytics.plan import get_rotation, set_rotation

    assert get_rotation(test_db) == ["chest", "legs", "back", "glutes", "shoulders"]
    set_rotation(test_db, ["legs", "chest", "legs", "back"])      # duplicates dropped, order kept
    test_db.commit()
    assert get_rotation(test_db) == ["legs", "chest", "back"]
    with pytest.raises(ValueError):
        set_rotation(test_db, ["chest", "yoga"])
    with pytest.raises(ValueError):
        set_rotation(test_db, [])
