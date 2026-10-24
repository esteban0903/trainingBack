"""Stand-in exercise names: Garmin workout fixes, continuous history and the display-name migration."""

import copy
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.migrations import migrate_data_v2
from backend.database.models import Base, Exercise, GarminWorkoutPush
from backend.garmin import exercise_fix
from backend.garmin.workout_push import restore_push
from backend.workouts.catalog import get_or_create_exercise
from backend.workouts.rules import resolve_exercise_info


def step(cat, name, weight=None):
    s = {"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": "interval"}, "category": cat, "exerciseName": name,
         "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": 10.0}
    if weight:
        s["weightValue"] = weight
        s["weightUnit"] = {"unitKey": "pound"}
    return s


def repeat(*steps, n=3):
    return {"type": "RepeatGroupDTO", "numberOfIterations": n, "workoutSteps": list(steps)}


def workout(wid, name, steps, updated):
    return {"workoutId": wid, "workoutName": name, "sportType": {"sportTypeKey": "strength_training"},
            "updatedDate": updated, "workoutSegments": [{"workoutSteps": steps}]}


class FakeGarmin:
    def __init__(self, workouts):
        self.db = {w["workoutId"]: w for w in workouts}
        self.updates = []

    def get_workouts(self, start, limit):
        return [{k: v for k, v in w.items() if k != "workoutSegments"} for w in self.db.values()]

    def get_workout_by_id(self, wid):
        return copy.deepcopy(self.db[wid])

    def update_workout(self, wid, payload):
        self.updates.append(wid)
        self.db[wid] = copy.deepcopy(payload)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def garmin_account():
    legs = workout(1, "Pierna (fuerza)", [
        step("SQUAT", "BARBELL_SIFF_SQUAT", 135),
        repeat(step("SQUAT", "DUMBBELL_SPLIT_SQUAT", 40), step("CRUNCH", "STEP_CLIMB", 30)),
        step("HIP_STABILITY", "WEIGHTED_STANDING_HIP_ABDUCTION", 190),
        step("CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE", 90),
        step("SQUAT", "LEG_PRESS", 300),
    ], "2026-10-20T10:00:00.0")
    glutes = workout(2, "Glúteo", [
        step(None, "GLUTE_BRIDGE", 185),
        step("SQUAT", "GOBLET_SQUAT", 35),
        step("HIP_STABILITY", "WEIGHTED_STANDING_HIP_ABDUCTION", 150),  # abduction: must stay
    ], "2026-10-21T10:00:00.0")
    shoulders = workout(3, "Hombro y brazo", [
        step("FLYE", "KNEELING_REAR_FLYE", 35),
        step("LATERAL_RAISE", "ALTERNATING_LATERAL_RAISE_WITH_STATIC_HOLD", 15),
        step("FLYE", "DUMBBELL_FLYE", 20),
    ], "2026-10-22T10:00:00.0")
    back = workout(4, "Espalda", [step("FLYE", "KNEELING_REAR_FLYE", 100), step("ROW", "SEATED_CABLE_ROW", 120)],
                   "2026-10-19T10:00:00.0")
    old_legs = workout(5, "Pierna vieja", [step("SQUAT", "BARBELL_SIFF_SQUAT", 95)], "2026-01-01T10:00:00.0")
    chest = workout(6, "Pecho", [step("BENCH_PRESS", "BARBELL_BENCH_PRESS", 135)], "2026-10-18T10:00:00.0")
    return FakeGarmin([legs, glutes, shoulders, back, old_legs, chest])


def names(fake, wid):
    return [f"{s['category']}/{s['exerciseName']}" for s in exercise_fix._all_exercise_steps(fake.db[wid])]


def test_preview_changes_nothing(db):
    fake = garmin_account()
    out = exercise_fix.fix_garmin_workouts(db, fake, apply=False)
    assert fake.updates == [] and db.query(GarminWorkoutPush).count() == 0
    by_id = {w["workout_id"]: w for w in out["workouts"]}
    assert {"from": "SQUAT/BARBELL_SIFF_SQUAT", "to": "SQUAT/BARBELL_BACK_SQUAT"} in by_id[1]["changes"]
    assert by_id[6]["changes"] == []
    assert out["workouts_to_change"] == 5


def test_apply_fixes_names_split_aware_and_backed_up(db):
    fake = garmin_account()
    out = exercise_fix.fix_garmin_workouts(db, fake, apply=True)

    assert names(fake, 1) == [
        "SQUAT/BARBELL_BACK_SQUAT", "LUNGE/DUMBBELL_LUNGE", "SQUAT/DUMBBELL_STEP_UP",
        "HIP_STABILITY/WEIGHTED_STANDING_ADDUCTION",  # leg day -> adduction
        "CALF_RAISE/WEIGHTED_SEATED_CALF_RAISE", "SQUAT/LEG_PRESS",
    ]
    assert names(fake, 2) == [
        "HIP_RAISE/BARBELL_HIP_THRUST_WITH_BENCH", "LUNGE/DUMBBELL_SIDE_LUNGE",
        "HIP_STABILITY/WEIGHTED_STANDING_HIP_ABDUCTION",  # glute day -> stays abduction
    ]
    assert names(fake, 3) == ["ROW/FACE_PULL", "LATERAL_RAISE/ONE_ARM_CABLE_LATERAL_RAISE",
                              "LATERAL_RAISE/DUMBBELL_LATERAL_RAISE"]
    assert names(fake, 4)[0] == "FLYE/KNEELING_REAR_FLYE"  # back day: reverse pec deck stand-in stays
    assert names(fake, 4)[1] == "ROW/V_GRIP_CABLE_ROW"
    # weights / reps / repeat groups untouched
    assert fake.db[1]["workoutSegments"][0]["workoutSteps"][1]["numberOfIterations"] == 3
    assert fake.db[1]["workoutSegments"][0]["workoutSteps"][0]["weightValue"] == 135

    # templates written last -> they stay the "most recently edited" ones; chest is touched too
    assert fake.updates.index(5) < min(fake.updates.index(i) for i in (1, 2, 3, 4, 6))
    assert 6 in fake.updates

    # every changed workout is restorable
    logs = db.query(GarminWorkoutPush).filter_by(status="RENAME").all()
    assert len(logs) == 5
    legs_log = next(l for l in logs if l.garmin_workout_id == 1)
    restore_push(db, fake, legs_log.id)
    assert names(fake, 1)[0] == "SQUAT/BARBELL_SIFF_SQUAT"
    assert json.loads(legs_log.changes_json)["exercise_renames"]


@pytest.mark.parametrize("old,new,key,display", [
    ("BARBELL_SIFF_SQUAT", "BARBELL_BACK_SQUAT", "BARBELL_SIFF_SQUAT", "Barbell Back Squat"),
    ("GLUTE_BRIDGE", "BARBELL_HIP_THRUST_WITH_BENCH", "GLUTE_BRIDGE", "Barbell Hip Thrust"),
    ("GOBLET_SQUAT", "DUMBBELL_SIDE_LUNGE", "GOBLET_SQUAT", "Dumbbell Side Lunge"),
    ("DUMBBELL_SPLIT_SQUAT", "DUMBBELL_LUNGE", "DUMBBELL_SPLIT_SQUAT", "Dumbbell Lunge"),
    ("STEP_CLIMB", "DUMBBELL_STEP_UP", "STEP_CLIMB", "Dumbbell Step-up"),
    ("ALTERNATING_LATERAL_RAISE_WITH_STATIC_HOLD", "ONE_ARM_CABLE_LATERAL_RAISE", "CABLE_LATERAL_RAISE", "Cable Lateral Raise"),
    ("KNEE_TO_CHEST", "HANGING_KNEE_RAISE", "KNEE_TO_CHEST", "Captain's Chair Knee Raise"),
    ("WEIGHTED_STANDING_CALF_RAISE", "WEIGHTED_SEATED_CALF_RAISE", "SEATED_CALF_EXTENSION", "Seated Calf Raise"),
    ("ANKLE_DORSIFLEXION_WITH_BAND", "SEATED_DUMBBELL_TOE_RAISE", "SEATED_TIBIALIS_RAISE_MACHINE", "Seated Tibialis Raise machine"),
    ("DUMBBELL_FLYE", "DUMBBELL_LATERAL_RAISE", "DUMBBELL_LATERAL_RAISE", "Dumbbell Lateral Raise"),
    ("SEATED_CABLE_ROW", "V_GRIP_CABLE_ROW", "V_GRIP_CABLE_ROW", "V Grip Cable Row"),
    ("SIT_UP", "WEIGHTED_CRUNCH", "WEIGHTED_CRUNCH", "Weighted Crunch"),
])
def test_old_and_new_garmin_names_are_the_same_exercise(old, new, key, display):
    assert resolve_exercise_info(old)[:2] == (key, display)
    assert resolve_exercise_info(new)[:2] == (key, display)


def test_context_dependent_names_still_resolve():
    # old stand-ins keep their workout/weight rules
    assert resolve_exercise_info("KNEELING_REAR_FLYE", activity_name="Hombro")[0] == "FACE_PULL"
    assert resolve_exercise_info("KNEELING_REAR_FLYE", activity_name="Espalda")[0] == "REVERSE_PEC_DECK"
    assert resolve_exercise_info("FACE_PULL", activity_name="Hombro")[0] == "FACE_PULL"
    assert resolve_exercise_info("WEIGHTED_STANDING_HIP_ABDUCTION", activity_name="Glúteo", best_weight_lb=150)[0] == "HIP_ABDUCTION"
    assert resolve_exercise_info("WEIGHTED_STANDING_HIP_ABDUCTION", activity_name="Pierna", best_weight_lb=190)[0] == "HIP_ADDUCTION"
    assert resolve_exercise_info("WEIGHTED_STANDING_ADDUCTION", activity_name="Pierna")[0] == "HIP_ADDUCTION"
    assert resolve_exercise_info("STEP_CLIMB")[2] == "Legs"  # was filed under Abs


def test_every_fix_target_resolves_to_a_known_exercise():
    for (_, old), (_, new, _) in exercise_fix.FIXES.items():
        if old in ("KNEELING_REAR_FLYE", "WEIGHTED_STANDING_HIP_ABDUCTION"):
            continue  # context dependent, covered above
        assert resolve_exercise_info(old)[0] == resolve_exercise_info(new)[0], old


def test_display_name_migration(db):
    siff = get_or_create_exercise(db, "BARBELL_SIFF_SQUAT", "SQUAT", display_name="Barbell Siff Squat", muscle_group="Legs")
    step_climb = get_or_create_exercise(db, "STEP_CLIMB", "CRUNCH", display_name="Step Climb", muscle_group="Abs")
    bench = get_or_create_exercise(db, "BARBELL_BENCH_PRESS", "BENCH_PRESS", display_name="Barbell Bench Press", muscle_group="Chest")
    db.commit()
    stats = migrate_data_v2(db)
    db.commit()
    assert db.get(Exercise, siff.id).display_name == "Barbell Back Squat"
    assert db.get(Exercise, step_climb.id).display_name == "Dumbbell Step-up"
    assert db.get(Exercise, step_climb.id).metadata_info.muscle_group == "Legs"
    assert db.get(Exercise, bench.id).display_name == "Barbell Bench Press"
    assert stats["renamed"] == 2
    assert migrate_data_v2(db)["renamed"] == 0  # idempotent
