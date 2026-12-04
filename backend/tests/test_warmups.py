"""Warm-up sets: automatic ramp with the working weight, full editing from the app, remembered choices."""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Base
from backend.garmin.workout_push import apply_overrides, apply_plan, set_warmups, warmups_of
from backend.workouts.warmups import ramp_weight, rules_for, save_rules, sets_for_today

LB = {"unitId": 9, "unitKey": "pound", "factor": 453.59237}


def _step(kind, w, reps):
    return {"type": "ExecutableStepDTO", "stepOrder": 0, "stepType": {"stepTypeKey": kind},
            "category": "BENCH_PRESS", "exerciseName": "BARBELL_BENCH_PRESS",
            "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": float(reps),
            "weightValue": float(w), "weightUnit": dict(LB)}


def _group(n, *steps):
    return {"type": "RepeatGroupDTO", "stepOrder": 0, "numberOfIterations": n, "endConditionValue": float(n),
            "workoutSteps": list(steps) + [{"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": "rest"},
                                            "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 90.0}]}


def _workout():
    return {"workoutName": "Pecho", "workoutSegments": [{"workoutSteps": [
        _group(1, _step("warmup", 40, 10)), _group(1, _step("warmup", 60, 10)), _group(1, _step("warmup", 90, 8)),
        _group(4, _step("interval", 95, 8))]}]}


def _plan(weight):
    sug = {"action": "HOLD", "suggested_weight": weight, "suggested_reps": "8", "suggested_sets": 4, "reasons": []}
    last = {"weight": weight, "reps_at_top": [8, 8, 8, 8], "sets": [{"weight": weight, "reps": 8}] * 4}
    return [{"exercise_key": "BARBELL_BENCH_PRESS", "name": "Bench", "suggestion": sug, "last": last}]


def _weights(w):
    return [r["weight"] for r in warmups_of(w)["BARBELL_BENCH_PRESS"]]


def test_ramp_stays_below_the_working_weight():
    assert ramp_weight(0.5, 260, 10, 45) == 125
    assert ramp_weight(0.75, 45, 10, 45) == 45
    assert ramp_weight(0.8, 20, 5) == 15


def test_plan_realigns_warmups():
    w = _workout()
    apply_plan(w, _plan(95.0))
    assert _weights(w) == [45, 55, 75]
    assert [r["reps"] for r in warmups_of(w)["BARBELL_BENCH_PRESS"]] == [10, 10, 8]


def test_editing_the_working_weight_moves_the_warmups():
    w = _workout()
    apply_overrides(w, {"edit": {"BARBELL_BENCH_PRESS": {"weight": 145}}})
    assert _weights(w) == [55, 75, 105]


def test_user_can_replace_remove_and_add_warmups():
    w = _workout()
    apply_overrides(w, {"warmups": {"BARBELL_BENCH_PRESS": [{"weight": 65, "reps": 6}]}})
    assert warmups_of(w)["BARBELL_BENCH_PRESS"] == [{"weight": 65, "reps": 6}]
    assert set_warmups(w, "BARBELL_BENCH_PRESS", [])
    assert warmups_of(w)["BARBELL_BENCH_PRESS"] == []
    top = w["workoutSegments"][0]["workoutSteps"]
    assert len(top) == 1 and top[0]["numberOfIterations"] == 4  # working sets untouched
    assert set_warmups(w, "BARBELL_BENCH_PRESS", [{"weight": 45, "reps": 10}, {"weight": 75, "reps": 5}])
    assert _weights(w) == [45, 75]
    assert w["workoutSegments"][0]["workoutSteps"][-1]["numberOfIterations"] == 4


def test_choices_are_remembered_and_scaled():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    save_rules(db, "chest", {"BARBELL_BENCH_PRESS": [{"weight": 50, "reps": 12}]}, {"BARBELL_BENCH_PRESS": 100})
    rule = rules_for(db, "chest")["BARBELL_BENCH_PRESS"]
    assert sets_for_today(rule, 100) == [{"weight": 50, "reps": 12}]
    assert sets_for_today(rule, 120) == [{"weight": 60, "reps": 12}]
    save_rules(db, "chest", {"BARBELL_BENCH_PRESS": []}, {})
    assert sets_for_today(rules_for(db, "chest")["BARBELL_BENCH_PRESS"], 100) == []
    save_rules(db, "chest", {"BARBELL_BENCH_PRESS": None}, {})
    assert rules_for(db, "chest") == {}
