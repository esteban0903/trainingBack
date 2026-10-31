"""Garmin exercise library (search ES/EN, groups, matching) and routine edits before sending."""

import copy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Base, GarminExerciseMatch
from backend.garmin.workout_push import POUND_UNIT, _all_steps, _is_exercise, apply_overrides
from backend.workouts import library


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def test_library_has_every_garmin_exercise():
    items = library.all_exercises()
    assert len(items) == 1527
    assert len({e["key"] for e in items}) == 1527
    assert {e["group"] for e in items} <= set(library.GROUPS)


def test_search_spanish_and_english(test_db):
    top = lambda q, **kw: [r["name"].lower() for r in library.search(test_db, q, **kw)]
    assert any("bench press" in n for n in top("press de banca")[:5])
    assert any("squat" in n for n in top("sentadilla")[:5])
    assert any("pull up" in n or "pull-up" in n or "pullup" in n for n in top("dominadas")[:8])
    assert any("deadlift" in n for n in top("peso muerto")[:5])
    assert any("curl" in n for n in top("curl biceps mancuerna")[:5])
    assert all(r["group"] == "Chest" for r in library.search(test_db, "", group="Chest"))
    chest = library.search(test_db, "pecho inclinado")
    assert chest and chest[0]["group"] == "Chest"


def test_search_prefers_exercises_with_a_demo(test_db):
    first = library.search(test_db, "barbell bench press")[0]
    test_db.add(GarminExerciseMatch(garmin_key=first["key"], source="exercisedb", external_id="x", media_name="Bench", score=1.0, how="auto"))
    test_db.commit()
    res = library.search(test_db, "barbell bench press")
    assert res[0]["has_media"] is True


def _step(order, cat, name, reps, w, kind="interval"):
    s = {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": kind},
         "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": reps, "category": cat, "exerciseName": name}
    if w:
        s["weightValue"] = w
        s["weightUnit"] = dict(POUND_UNIT)
    return s


def _rest(order):
    return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": "rest"},
            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 120.0}


def _group(order, n, steps):
    return {"type": "RepeatGroupDTO", "stepOrder": order, "numberOfIterations": n, "endConditionValue": float(n), "workoutSteps": steps}


def _workout():
    return {"workoutName": "Pecho + triceps", "workoutSegments": [{"workoutSteps": [
        _group(1, 3, [_step(2, "BENCH_PRESS", "BARBELL_BENCH_PRESS", 8, 100), _rest(3)]),
        _group(4, 3, [_step(5, "BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", 12, 30), _rest(6)]),
    ]}]}


def _keys(w):
    return [(s.get("exerciseName"), s.get("weightValue")) for s, _ in _all_steps(w) if _is_exercise(s)]


def test_remove_exercise_drops_group_and_its_rest():
    w = _workout()
    res = apply_overrides(w, {"remove": ["INCLINE_DUMBBELL_BENCH_PRESS"]})
    assert res["removed"] == ["INCLINE_DUMBBELL_BENCH_PRESS"]
    assert _keys(w) == [("BARBELL_BENCH_PRESS", 100)]
    assert len(w["workoutSegments"][0]["workoutSteps"]) == 1


def test_edit_sets_reps_weight():
    w = _workout()
    res = apply_overrides(w, {"edit": {"BARBELL_BENCH_PRESS": {"sets": 4, "reps": 6, "weight": 110}}})
    g = w["workoutSegments"][0]["workoutSteps"][0]
    assert g["numberOfIterations"] == 4 and g["endConditionValue"] == 4.0
    step = g["workoutSteps"][0]
    assert step["weightValue"] == 110.0 and step["endConditionValue"] == 6.0
    assert res["edited"] == ["BARBELL_BENCH_PRESS"]


def test_add_exercise_appends_group_and_renumbers():
    w = _workout()
    res = apply_overrides(w, {"add": [{"category": "CURL", "exercise": "BARBELL_BICEPS_CURL", "sets": 3, "reps": 10, "weight": 40}]})
    assert res["added"] == ["CURL|BARBELL_BICEPS_CURL"]
    steps = w["workoutSegments"][0]["workoutSteps"]
    assert len(steps) == 3
    new = steps[-1]
    assert new["numberOfIterations"] == 3
    ex, rest = new["workoutSteps"]
    assert ex["exerciseName"] == "BARBELL_BICEPS_CURL" and ex["weightValue"] == 40.0
    assert rest["endConditionValue"] == 120.0  # copies the rest the user already uses
    orders = []
    def walk(ss):
        for s in ss:
            orders.append(s["stepOrder"])
            walk(s.get("workoutSteps") or [])
    walk(steps)
    assert orders == list(range(1, len(orders) + 1))


def test_no_overrides_is_a_noop():
    w = _workout()
    before = copy.deepcopy(w)
    apply_overrides(w, None)
    assert w == before


def test_common_names_find_garmin_names(test_db):
    names = lambda q: [r["name"].lower() for r in library.search(test_db, q)[:8]]
    assert any("hip thrust" in n or "hip raise" in n or "glute bridge" in n for n in names("hip thrust"))
    assert any("lat pull-down" in n for n in names("jalon al pecho"))
    assert any("lat pull-down" in n for n in names("lat pulldown"))
    assert any("romanian deadlift" in n for n in names("rdl"))


def test_media_versions_work_right_after_boot(test_db, monkeypatch):
    """A fresh serverless VM has a tiny monotonic clock: the cache must not look 'fresh' before it was ever loaded."""
    import time as _time

    from backend.database.models import Exercise, ExerciseMedia
    from backend.media import service

    ex = Exercise(name="MILITARY_PRESS", display_name="Military Press", default_category="SHOULDER_PRESS")
    test_db.add(ex)
    test_db.flush()
    test_db.add(ExerciseMedia(exercise_id=ex.id, status="OK", data=b"x"))
    test_db.commit()
    service.invalidate_versions()
    monkeypatch.setattr(_time, "monotonic", lambda: 5.0)
    assert ex.id in service.media_versions(test_db)
    service.invalidate_versions()
