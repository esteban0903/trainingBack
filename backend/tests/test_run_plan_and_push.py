"""Weight increments, 2-month progression, running-aware loads, week planner and Garmin workout updates."""

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.analytics.plan import get_today_plan
from backend.analytics.run_plan import apply_running_context, get_runs, load_score, plan_week, replace_planned_runs
from backend.database.models import Activity, Base, ExerciseSet, StrengthExercise, StrengthWorkout
from backend.garmin.workout_push import apply_plan, find_templates, to_pounds
from backend.recommendations.engine import build_suggestion
from backend.workouts.catalog import get_or_create_exercise
from backend.workouts.increments import weight_increment


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _s(d, w, reps):
    return {"date": d, "weight": w, "reps_at_top": reps, "sets": [{"weight": w, "reps": r} for r in reps],
            "working_sets": len(reps), "warmup_sets": 0, "volume": w * sum(reps)}


def test_weight_increments():
    assert weight_increment("BARBELL_BENCH_PRESS") == 10
    assert weight_increment("SINGLE_ARM_CABLE_ROW") == 10
    assert weight_increment("LEG_PRESS") == 10
    assert weight_increment("GLUTE_BRIDGE") == 10
    assert weight_increment("MILITARY_PRESS") == 10
    assert weight_increment("BARBELL_SIFF_SQUAT") == 10  # barbell back squat: 5 lb per side
    assert weight_increment("BARBELL_DEADLIFT") == 10
    assert weight_increment("PEC_DECK") == 5
    assert weight_increment("INCLINE_DUMBBELL_BENCH_PRESS") == 5


def test_two_month_best_brings_weight_back_up():
    # Dropped to 120 three weeks ago and stayed there; 130 x 8 was done 6 weeks ago.
    sessions = [_s("2026-10-19", 120, [8, 8, 7]), _s("2026-10-12", 120, [8, 7, 7]),
                _s("2026-10-05", 120, [7, 7, 6]), _s("2026-09-07", 130, [8, 8, 8])]
    sug = build_suggestion(sessions, 10)
    assert sug["action"] == "INCREASE_WEIGHT"
    assert sug["suggested_weight"] == 130
    assert sug["history"]["best_weight"] == 130


def test_falling_reps_trigger_deload_but_flat_reps_do_not():
    sessions = [_s("2026-10-19", 100, [10, 9, 8]), _s("2026-10-12", 100, [10, 9, 8]),
                _s("2026-10-05", 100, [10, 10, 8])]
    sug = build_suggestion(sessions, 5)
    assert sug["action"] == "DELOAD"
    assert sug["suggested_weight"] == 90  # ~10% back, in whole 5 lb steps

    flat = [_s("2026-10-19", 25, [10, 10, 10, 10]), _s("2026-10-12", 25, [10, 10, 10, 10]),
            _s("2026-10-05", 25, [10, 10, 10, 10])]
    assert build_suggestion(flat, 5)["action"] == "ADD_REPS"

    light = [_s("2026-10-19", 25, [10, 9, 8]), _s("2026-10-12", 25, [10, 9, 9]), _s("2026-10-05", 25, [12, 12, 12])]
    assert build_suggestion(light, 5)["suggested_weight"] == 25  # 25 -> 20 would be a 20% cut: hold instead


def test_sessions_without_reps_are_ignored():
    sessions = [_s("2026-10-16", 100, [0]), _s("2026-10-09", 100, [12, 11, 10, 10]),
                _s("2026-10-02", 100, [11, 11, 10, 10])]
    sug = build_suggestion(sessions, 5)
    assert sug["action"] == "ADD_REPS"
    assert sug["suggested_weight"] == 100


def test_no_deload_when_close_to_top_of_range():
    sessions = [_s("2026-10-15", 35, [10, 12, 12, 12]), _s("2026-10-09", 35, [12, 12, 12, 12]),
                _s("2026-10-01", 35, [12, 12, 12, 11])]
    sug = build_suggestion(sessions, 5)
    assert sug["action"] != "DELOAD"
    assert sug["suggested_weight"] == 35


def test_running_context_only_affects_lower_body():
    runs = {date(2026, 10, 20): {"kind": "intervals", "label": "Intervals", "hard": True}}
    legs = load_score(runs, date(2026, 10, 21), "legs")
    chest = load_score(runs, date(2026, 10, 21), "chest")
    assert legs["level"] == "fatigued" and legs["notes"]
    assert chest["score"] == 0

    sug = {"action": "INCREASE_WEIGHT", "headline": "", "suggested_weight": 240.0, "suggested_sets": 4,
           "suggested_reps": "8-10", "reasons": [], "increment": 10.0}
    held = apply_running_context(sug, legs, 230.0, [12, 12, 12, 12])
    assert held["action"] == "HOLD" and held["suggested_weight"] == 230.0
    assert held["running_adjustment"]["changed"] is True

    heavy = load_score({**runs, date(2026, 10, 21): {"kind": "long", "label": "Long run", "hard": True}}, date(2026, 10, 21), "legs")
    assert heavy["level"] == "heavy"
    assert apply_running_context(sug, heavy, 230.0, [12])["suggested_weight"] == 220.0


def test_week_planner_moves_legs_away_from_hard_runs(test_db):
    # Monday: intervals on Tuesday. Legs should not land on Tue/Wed if it can be avoided.
    monday = date(2026, 10, 26)
    replace_planned_runs(test_db, monday, date(2026, 11, 1), [{"date": date(2026, 10, 27), "kind": "intervals"}])
    test_db.commit()
    week = plan_week(test_db, monday, ["chest", "legs", "back", "glutes", "shoulders"], {}, False)
    by_split = {v: k for k, v in week["assigned"].items()}
    assert len(by_split) == 5
    for s in ("legs", "glutes"):
        assert by_split[s] not in ("2026-10-27", "2026-10-28")
    runs = get_runs(test_db, monday, date(2026, 11, 1), monday)
    assert runs[date(2026, 10, 27)]["source"] == "planned"


def test_today_plan_exposes_week_and_runs(test_db):
    replace_planned_runs(test_db, date(2026, 10, 26), date(2026, 11, 1), [{"date": date(2026, 10, 28), "kind": "easy"}])
    test_db.commit()
    p = get_today_plan(test_db, date(2026, 10, 28))
    assert len(p["week"]) == 7
    assert p["run_today"]["kind"] == "easy"


# ---------------- Garmin workout update ----------------

LB = {"unitId": 9, "unitKey": "pound", "factor": 453.59237}
KG = {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}


def _step(order, cat, name, reps, w, unit=LB, kind="interval"):
    return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": kind},
            "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": float(reps),
            "category": cat, "exerciseName": name, "weightValue": w, "weightUnit": unit, "description": None}


def _rest(order):
    return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": "rest"},
            "endCondition": {"conditionTypeKey": "lap.button"}, "endConditionValue": 0.0}


def _group(order, n, steps):
    return {"type": "RepeatGroupDTO", "stepOrder": order, "numberOfIterations": n, "workoutSteps": steps}


def _plan_ex(key, name, w, reps_top, sug_w, sug_reps, action, sets=4):
    return {"exercise_key": key, "name": name, "skipped_last_time": False,
            "last": {"weight": w, "reps_at_top": reps_top},
            "suggestion": {"action": action, "suggested_weight": sug_w, "suggested_sets": sets, "suggested_reps": sug_reps}}


def test_find_templates_uses_latest_and_skips_copies():
    ws = [
        {"workoutId": 1, "workoutName": "pierna", "sportType": {"sportTypeKey": "strength_training"}, "updatedDate": "2026-03-01T00:00:00.0"},
        {"workoutId": 2, "workoutName": "Pierna ( fuerza)", "sportType": {"sportTypeKey": "strength_training"}, "updatedDate": "2026-10-20T00:00:00.0"},
        {"workoutId": 3, "workoutName": "Copia de Gluteo", "sportType": {"sportTypeKey": "strength_training"}, "updatedDate": "2026-10-21T00:00:00.0"},
        {"workoutId": 4, "workoutName": "Gluteo", "sportType": {"sportTypeKey": "strength_training"}, "updatedDate": "2026-10-15T00:00:00.0"},
        {"workoutId": 5, "workoutName": "Full tren superior", "sportType": {"sportTypeKey": "strength_training"}},
        {"workoutId": 6, "workoutName": "6x400", "sportType": {"sportTypeKey": "running"}},
    ]
    t = find_templates(ws)
    assert t["legs"]["workoutId"] == 2
    assert t["glutes"]["workoutId"] == 4
    assert set(t) == {"legs", "glutes"}


def test_apply_plan_updates_only_working_sets():
    workout = {"workoutName": "Pierna ( fuerza)", "workoutSegments": [{"workoutSteps": [
        _group(1, 1, [_step(2, "SQUAT", "LEG_PRESS", 12, 90.0), _rest(3)]),            # ramp-up set
        _group(4, 4, [_step(5, "SQUAT", "LEG_PRESS", 12, 230.0), _rest(6)]),           # working sets
        _group(7, 4, [_step(8, "CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE", 12, 77.0, KG), _rest(9)]),
        _group(10, 4, [_step(11, "PLANK", "PLANK", 1, None), _rest(12)]),
    ]}]}
    assert to_pounds(workout) == 1
    exercises = [
        _plan_ex("LEG_PRESS", "Leg Press", 230, [12, 12, 12, 12], 240.0, "8-10", "INCREASE_WEIGHT"),
        _plan_ex("SEATED_CALF_EXTENSION", "Seated Calf Extension", 170, [12, 12, 10, 10], 170.0, "11-12", "ADD_REPS"),
    ]
    out = apply_plan(workout, exercises, "Auto plan")
    steps = workout["workoutSegments"][0]["workoutSteps"]
    ramp, work, calf = steps[0]["workoutSteps"][0], steps[1]["workoutSteps"][0], steps[2]["workoutSteps"][0]
    assert ramp["weightValue"] == 120.0 and ramp["description"].startswith("Calentamiento")  # ramp follows the working weight
    assert work["weightValue"] == 240.0 and work["endConditionValue"] == 10.0
    assert work["description"] == "Hoy 240: 10-9-8-8 | Antes 230: 12-12-12-12 | +10 lb"
    assert calf["description"] == "Hoy 170: 12-12-11-11 | Antes 170: 12-12-10-10 | +1 rep"
    assert calf["weightUnit"]["unitKey"] == "pound" and calf["weightValue"] == 170.0
    assert out["unmatched_in_workout"] == ["PLANK"]
    assert {c["exercise_key"] for c in out["changes"]} == {"LEG_PRESS", "SEATED_CALF_EXTENSION"}
    assert workout["description"] == "Auto plan"


def test_note_keeps_workout_weight_when_history_has_none():
    workout = {"workoutName": "Gluteo", "workoutSegments": [{"workoutSteps": [
        _group(1, 4, [_step(2, "HIP_STABILITY", "WEIGHTED_STANDING_REAR_LEG_RAISE", 12, 110.0), _rest(3)]),
    ]}]}
    out = apply_plan(workout, [_plan_ex("GLUTE_KICKBACK", "Glute Kickback", 0, [10, 10, 10, 10], 0.0, "11", "ADD_REPS")])
    step = workout["workoutSegments"][0]["workoutSteps"][0]["workoutSteps"][0]
    assert step["weightValue"] == 110.0
    assert step["description"].startswith("Hoy 110: 11-11-11-11")
    assert out["changes"][0]["to_weight"] == 110.0


# ------------------------------------------------------------------ set-by-set notes
def test_set_plan_keeps_drop_sets_and_note_fits_the_watch():
    from backend.garmin.workout_push import NOTE_MAX_CHARS, _note
    from backend.recommendations.engine import build_set_plan
    last = {"weight": 130, "reps_at_top": [12, 12, 12],
            "sets": [{"weight": 130, "reps": 12}, {"weight": 130, "reps": 12}, {"weight": 130, "reps": 12},
                     {"weight": 120, "reps": 10}]}
    sug = {"action": "INCREASE_WEIGHT", "suggested_weight": 140.0, "suggested_sets": 4, "suggested_reps": "9-12",
           "increment": 10.0}
    plan = build_set_plan(sug, last)
    assert plan == [{"weight": 140.0, "reps": 12}, {"weight": 140.0, "reps": 11}, {"weight": 140.0, "reps": 10},
                    {"weight": 130.0, "reps": 9}]
    note = _note({"suggestion": {**sug, "set_plan": plan}, "last": last})
    assert note == "Hoy 140: 12-11-10, 130: 9 | Antes 130: 12-12-12, 120: 10 | +10 lb"
    assert len(note) <= NOTE_MAX_CHARS


def test_note_for_skip_and_injury():
    from backend.garmin.workout_push import _note
    skip = {"suggestion": {"action": "SKIP", "suggested_weight": 0, "suggested_sets": 3, "suggested_reps": "8",
                           "injury_adjustment": {"label": "Elbow crease (left)"}}, "last": {"weight": 55, "reps_at_top": [10]}}
    assert _note(skip).startswith("SALTAR hoy - lesion")
    inj = {"suggestion": {"action": "DELOAD", "suggested_weight": 110.0, "suggested_sets": 3, "suggested_reps": "6-8",
                          "increment": 10.0, "injury_adjustment": {"label": "x"}},
           "last": {"weight": 130, "reps_at_top": [8, 8, 6]}}
    assert _note(inj) == "Hoy 110: 8-7-6 | Antes 130: 8-8-6 | lesion -20 lb"


def test_apply_plan_sets_the_number_of_sets_but_not_in_supersets():
    workout = {"workoutName": "Pierna ( fuerza)", "workoutSegments": [{"workoutSteps": [
        _group(1, 4, [_step(2, "SQUAT", "LEG_PRESS", 12, 250.0), _rest(3)]),
        _group(4, 4, [_step(5, "LEG_CURL", "WEIGHTED_LEG_CURL", 12, 100.0), _rest(6),
                      _step(7, "CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE", 12, 170.0), _rest(8)]),
    ]}]}
    out = apply_plan(workout, [
        _plan_ex("LEG_PRESS", "Leg Press", 250, [12, 12, 12], 250.0, "10-12", "HOLD", sets=3),
        _plan_ex("WEIGHTED_LEG_CURL", "Weighted Leg Curl", 100, [10, 10], 100.0, "10", "HOLD", sets=3),
    ])
    steps = workout["workoutSegments"][0]["workoutSteps"]
    assert steps[0]["numberOfIterations"] == 3          # own block: 4 -> 3 sets
    assert steps[1]["numberOfIterations"] == 4          # superset with calves: kept
    changed = {c["exercise_key"]: c["sets_changed"] for c in out["changes"]}
    assert changed == {"LEG_PRESS": True, "WEIGHTED_LEG_CURL": False}


def test_edit_rewrites_the_note_on_the_watch():
    from backend.garmin.workout_push import apply_overrides

    workout = {"workoutName": "Pierna ( fuerza)", "workoutSegments": [{"workoutSteps": [
        _group(1, 4, [_step(2, "CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE", 10, 175.0), _rest(3)]),
    ]}]}
    step = workout["workoutSegments"][0]["workoutSteps"][0]["workoutSteps"][0]
    step["description"] = "4x8-10 @ 175 lb | last 170x12,12,12,12 | UP +5 lb"
    apply_overrides(workout, {"edit": {"SEATED_CALF_EXTENSION": {"weight": 170, "reps": 12, "sets": 4}}})
    assert step["weightValue"] == 170.0 and step["endConditionValue"] == 12.0
    assert step["description"] == "4x12 @ 170 lb | last 170x12,12,12,12 | edited in app"


def test_routine_excludes_are_stored_per_split(test_db):
    from backend.workouts.routine_rules import excluded_for, set_excludes

    set_excludes(test_db, "glutes", ["barbell_siff_squat"])
    set_excludes(test_db, "legs", ["DUMBBELL_REVERSE_LUNGE_TO_HIGH_KNEE_AND_PRESS"])
    assert excluded_for(test_db, "glutes") == ["BARBELL_SIFF_SQUAT"]
    assert excluded_for(test_db, "legs") == ["DUMBBELL_REVERSE_LUNGE_TO_HIGH_KNEE_AND_PRESS"]
    assert excluded_for(test_db, "chest") == []
    set_excludes(test_db, "glutes", [])
    assert excluded_for(test_db, "glutes") == []


def test_superset_sets_change_only_when_both_exercises_agree():
    def build():
        return {"workoutName": "Pierna ( fuerza)", "workoutSegments": [{"workoutSteps": [
            _group(1, 4, [_step(2, "LEG_CURL", "WEIGHTED_LEG_CURL", 12, 100.0), _rest(3),
                          _step(4, "CRUNCH", "WEIGHTED_LEG_EXTENSIONS", 12, 130.0), _rest(5)]),
        ]}]}

    curl = _plan_ex("WEIGHTED_LEG_CURL", "Weighted Leg Curl", 100, [10, 10, 10], 100.0, "10", "HOLD", sets=3)
    agree = build()
    apply_plan(agree, [curl, _plan_ex("WEIGHTED_LEG_EXTENSIONS", "Weighted Leg Extensions", 130, [11, 11, 11], 130.0, "11", "HOLD", sets=3)])
    assert agree["workoutSegments"][0]["workoutSteps"][0]["numberOfIterations"] == 3

    differ = build()
    apply_plan(differ, [curl, _plan_ex("WEIGHTED_LEG_EXTENSIONS", "Weighted Leg Extensions", 130, [11, 11, 11, 11], 130.0, "11", "HOLD", sets=4)])
    assert differ["workoutSegments"][0]["workoutSteps"][0]["numberOfIterations"] == 4
