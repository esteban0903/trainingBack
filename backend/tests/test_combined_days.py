"""Combined days (chest + back in one session), per-date overrides, assisted exercises."""

import json
from datetime import date, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Activity, Base


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_names_and_keys():
    from backend.workouts.naming import classify_split_from_name, combo_key, meta_for, parts_of

    assert classify_split_from_name("Pecho + triceps") == "chest"
    assert classify_split_from_name("Espalda") == "back"
    assert classify_split_from_name("Pecho + Espalda") == "chest+back"
    assert classify_split_from_name("espalda y pecho") == "chest+back"
    assert classify_split_from_name("Full tren superior") == "upper"
    assert combo_key(["back", "chest"]) == "chest+back"  # always the usual order
    assert len(parts_of(combo_key(["chest", "back", "legs"]))) == 2  # two at most
    assert parts_of("chest+back") == ["chest", "back"] and parts_of(None) == []
    assert meta_for("chest+back")["label"].count("+") >= 1 and meta_for("nope") is None


def test_override_saved_per_date_and_validated():
    from backend.analytics.plan import get_day_overrides, normalize_split, set_day_override

    db = _db()
    set_day_override(db, date.today(), ["back", "chest"])
    assert get_day_overrides(db)[date.today().isoformat()] == ["chest", "back"]
    set_day_override(db, date.today(), [])  # rest
    assert get_day_overrides(db)[date.today().isoformat()] == []
    set_day_override(db, date.today(), None)  # the usual week again
    assert get_day_overrides(db) == {}
    for bad in (["abs"], ["chest", "back", "legs"]):
        try:
            set_day_override(db, date.today(), bad)
            raise AssertionError("should have been refused")
        except ValueError:
            pass
    assert normalize_split("back+chest") == "chest+back" and normalize_split("chest") == "chest"
    assert normalize_split("abs") is None and normalize_split(None) is None


def test_week_and_done_for_each_part():
    from backend.analytics.plan import get_today_plan, set_day_override, set_schedule

    db = _db()
    monday = date(2026, 12, 7)
    set_schedule(db, ["legs", None, "chest", None, "glutes", "back", None])
    set_day_override(db, monday + timedelta(days=2), ["chest", "back"])  # Wednesday: chest + back
    set_day_override(db, monday + timedelta(days=4), [])  # Friday: rest
    db.commit()
    plan = get_today_plan(db, monday + timedelta(days=2))
    week = {d["date"]: d for d in plan["week"]}
    wed, fri = week[(monday + timedelta(days=2)).isoformat()], week[(monday + timedelta(days=4)).isoformat()]
    assert wed["gym"]["split"] == "chest+back" and wed["override"] == ["chest", "back"]
    assert fri["gym"] is None and fri["override"] == []
    assert plan["suggested_split"] == "chest+back"

    # a Wednesday done as chest+back counts for both
    db.add(Activity(garmin_activity_id=1, activity_name="Pecho + Espalda", original_name="Pecho + Espalda",
                    activity_type="STRENGTH_TRAINING", workout_split="chest+back",
                    start_time_local=datetime(2026, 12, 9, 7, 0), duration_seconds=3600))
    db.commit()
    plan = get_today_plan(db, monday + timedelta(days=3))
    done = {s["key"] for s in plan["splits"] if s["done_this_week"]}
    assert {"chest", "back"} <= done


def test_combined_workout_goes_to_the_watch_as_one_workout():
    import backend.garmin.workout_push as wp
    from backend.database.models import GarminWorkoutPush

    db = _db()

    def step(order, name, w):
        return {"type": "ExecutableStepDTO", "stepOrder": order, "stepId": 900 + order, "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": 10.0, "category": name,
                "exerciseName": name, "weightValue": w, "weightUnit": {"unitKey": "pound"}, "description": None}

    def rest(order):
        return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": "rest"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 90.0}

    def routine(wid, name, ex):
        return {"workoutId": wid, "workoutName": name, "ownerId": 5, "workoutSegments": [{"workoutSteps": [
            {"type": "RepeatGroupDTO", "stepOrder": 1, "numberOfIterations": 3, "workoutSteps": [step(2, ex, 100.0), rest(3)]}]}]}

    class G:
        def __init__(self):
            self.uploaded, self.updated, self.scheduled = [], [], []
            self.src = {1: routine(1, "Pecho + triceps", "BENCH_PRESS"), 2: routine(2, "Espalda", "ROW")}

        def get_workouts(self, a, b):
            return [{"workoutId": i, "workoutName": w["workoutName"], "updatedDate": "2026-12-01T00:00:00.0",
                     "sportType": {"sportTypeKey": "strength_training"}} for i, w in self.src.items()]

        def get_workout_by_id(self, wid):
            return json.loads(json.dumps(self.src[wid]))

        def upload_workout(self, w):
            self.uploaded.append(w)
            self.src[99] = {**json.loads(json.dumps(w)), "workoutId": 99}
            return {"workoutId": 99}

        def update_workout(self, wid, w):
            self.updated.append((wid, w))

        def schedule_workout(self, wid, day):
            self.scheduled.append((wid, day))
            return {"workoutScheduleId": 5}

        def get_scheduled_workouts(self, *a, **k):
            return {}

    def ex(key, w):
        return {"exercise_key": key, "name": key, "skipped_last_time": False, "part": "chest" if key == "BENCH_PRESS" else "back",
                "last": {"weight": w, "reps_at_top": [10] * 3},
                "suggestion": {"action": "HOLD", "suggested_weight": w, "suggested_sets": 3, "suggested_reps": "10"}}

    plan = {"week": [], "selected_split": "chest+back",
            "plan": {"exercises": [ex("BENCH_PRESS", 135.0), ex("ROW", 120.0)], "load_context": {}}}
    g = G()
    orig = wp.get_today_plan
    try:
        wp.get_today_plan = lambda db, d, split=None: plan
        r = wp.push_session(db, g, date(2026, 12, 9), "chest+back")
        assert r["status"] == "SUCCESS", r
        assert len(g.uploaded) == 1 and r["workout_id"] == 99
        sent = g.uploaded[0]
        assert "workoutId" not in sent and sent["workoutName"] == "Pecho + triceps + Espalda"
        steps = [s["exerciseName"] for grp in sent["workoutSegments"][0]["workoutSteps"] for s in grp["workoutSteps"] if s.get("exerciseName")]
        assert steps == ["BENCH_PRESS", "ROW"]
        weights = [s.get("weightValue") for grp in sent["workoutSegments"][0]["workoutSteps"] for s in grp["workoutSteps"] if s.get("exerciseName")]
        assert weights == [135.0, 120.0]
        assert g.src[1]["workoutSegments"][0]["workoutSteps"][0]["workoutSteps"][0]["weightValue"] == 100.0  # originals untouched
        assert g.scheduled == [(99, "2026-12-09")]
        # the next time it is the same combined workout, updated in place
        r2 = wp.push_session(db, g, date(2026, 12, 16), "chest+back")
        assert r2["status"] == "SUCCESS" and len(g.uploaded) == 1 and g.updated and g.updated[-1][0] == 99
    finally:
        wp.get_today_plan = orig
    assert db.query(GarminWorkoutPush).count() == 2


def test_assisted_exercise_is_remembered_and_shown_on_the_watch():
    from backend.garmin.workout_push import _note
    from backend.workouts.assist import get_assist, set_assist

    db = _db()
    assert set_assist(db, "body_weight_dip", 60) == {"BODY_WEIGHT_DIP": 60.0}
    assert get_assist(db)["BODY_WEIGHT_DIP"] == 60.0
    ex = {"assist_lb": 60.0, "last": {"weight": 0.0, "reps_at_top": [8, 8, 8]},
          "suggestion": {"action": "INCREASE_REPS", "suggested_weight": 0.0, "suggested_sets": 3, "suggested_reps": "9"}}
    assert "Asistido 60" in _note(ex)
    assert set_assist(db, "BODY_WEIGHT_DIP", 0) == {}


def test_auto_mode_places_pending_sessions_around_runs_and_overrides():
    from backend.analytics.plan import get_today_plan, set_auto, set_day_override, set_schedule
    from backend.database.models import PlannedRun
    from backend.workouts.naming import parts_of

    db = _db()
    set_schedule(db, ["legs", None, "chest", None, "glutes", "back", None])
    set_auto(db, True)
    db.add(Activity(garmin_activity_id=1, activity_name="Pierna", original_name="Pierna", activity_type="STRENGTH_TRAINING",
                    workout_split="legs", start_time_local=datetime(2026, 12, 7, 7, 0), duration_seconds=3600))
    db.add(PlannedRun(run_date=date(2026, 12, 10), kind="long", title="Long run"))  # Thursday
    db.commit()
    wed = date(2026, 12, 9)
    plan = get_today_plan(db, wed)
    assert plan["mode"] == "auto"
    placed = {d["date"]: d["gym"]["split"] for d in plan["week"] if d["gym"] and d["gym"]["status"] == "suggested"}
    covered = {p for v in placed.values() for p in parts_of(v)}
    assert covered == {"chest", "back", "glutes"} and plan["unscheduled"] == []
    glute_day = next(d for d, v in placed.items() if "glutes" in parts_of(v))
    assert glute_day not in ("2026-12-08", "2026-12-11")  # not the day after legs, not the day after the long run
    # what the user picked for a date is respected and the rest goes around it
    set_day_override(db, wed, ["chest", "back"])
    db.commit()
    plan = get_today_plan(db, wed)
    assert plan["suggested_split"] == "chest+back"
    placed = {d["date"]: d["gym"]["split"] for d in plan["week"] if d["gym"] and d["gym"]["status"] == "suggested"}
    assert sum("chest" in parts_of(v) for v in placed.values()) == 1 and sum("glutes" in parts_of(v) for v in placed.values()) == 1


def test_auto_mode_puts_the_session_skipped_last_week_first():
    from backend.analytics.plan import get_today_plan, set_auto, set_schedule

    db = _db()
    set_schedule(db, ["legs", None, "chest", None, "glutes", "back", None])
    set_auto(db, True)
    # last week: glutes, chest, back (no legs); the week before: legs
    rows = [("legs", date(2026, 11, 23)), ("glutes", date(2026, 11, 30)), ("chest", date(2026, 12, 2)), ("back", date(2026, 12, 3))]
    for i, (split, d) in enumerate(rows):
        db.add(Activity(garmin_activity_id=10 + i, activity_name=split, original_name=split, activity_type="STRENGTH_TRAINING",
                        workout_split=split, start_time_local=datetime(d.year, d.month, d.day, 7, 0), duration_seconds=3600))
    db.commit()
    plan = get_today_plan(db, date(2026, 12, 7))  # Monday, nothing trained yet this week
    assert plan["suggested_split"] == "legs"  # the one left longest untrained (not the usual first-of-rotation by chance)
    rows2 = [("glutes", date(2026, 11, 23)), ("legs", date(2026, 11, 30))]
    db2 = _db()
    set_schedule(db2, ["legs", None, "chest", None, "glutes", "back", None])
    set_auto(db2, True)
    for i, (split, d) in enumerate(rows2 + [("chest", date(2026, 12, 2)), ("back", date(2026, 12, 3))]):
        db2.add(Activity(garmin_activity_id=20 + i, activity_name=split, original_name=split, activity_type="STRENGTH_TRAINING",
                         workout_split=split, start_time_local=datetime(d.year, d.month, d.day, 7, 0), duration_seconds=3600))
    db2.commit()
    assert get_today_plan(db2, date(2026, 12, 7))["suggested_split"] == "glutes"  # legs went last week, glutes did not


def test_stopping_during_a_run_makes_it_harder():
    from backend.running.effort import History, analyze, breaks_from_typed_splits
    from backend.database.models import RunningActivity

    typed = {"splits": [{"type": "RWD_STAND", "duration": 7}, {"type": "RWD_RUN", "duration": 600},
                        {"type": "INTERVAL_ACTIVE", "duration": 900},
                        {"type": "RWD_WALK", "duration": 50}, {"type": "RWD_STAND", "duration": 12},
                        {"type": "RWD_RUN", "duration": 300}, {"type": "RWD_WALK", "duration": 70},
                        {"type": "RWD_RUN", "duration": 100}, {"type": "RWD_WALK", "duration": 66}]}
    assert breaks_from_typed_splits(typed) == {"count": 3, "seconds": 198}  # walk + stand together is one stop
    assert breaks_from_typed_splits({}) == {"count": 0, "seconds": 0}

    def run(breaks):
        a = Activity(id=1, garmin_activity_id=1, activity_name="Carrera Suave", activity_type="RUNNING",
                     start_time_local=datetime(2026, 12, 10, 6, 0), duration_seconds=1500, average_hr=140, max_hr=170,
                     aerobic_te=2.4, metrics_json=json.dumps({"breaks": breaks}))
        a.running = RunningActivity(distance_meters=3000, average_pace_sec_km=490)
        return analyze(a, History([]))

    assert run({"count": 0, "seconds": 0})["effort"] == "easy"
    assert run({"count": 1, "seconds": 40})["effort"] == "moderate"
    hard = run({"count": 4, "seconds": 208})
    assert hard["effort"] == "hard" and "walk or stop 4 times" in hard["reasons"][0]


def test_auto_mode_never_puts_gym_on_a_running_day():
    from backend.analytics.plan import get_today_plan, set_auto, set_schedule
    from backend.database.models import PlannedRun
    from backend.workouts.naming import parts_of

    db = _db()
    set_schedule(db, ["legs", None, "chest", None, "glutes", "back", None])
    set_auto(db, True)
    for d in (date(2026, 12, 15), date(2026, 12, 17), date(2026, 12, 20)):
        db.add(PlannedRun(run_date=d, kind="easy", title="Easy"))
    db.commit()
    plan = get_today_plan(db, date(2026, 12, 14))
    placed = {d["date"]: d["gym"]["split"] for d in plan["week"] if d["gym"]}
    assert not {"2026-12-15", "2026-12-17", "2026-12-20"} & set(placed)
    # Monday, Wednesday, Friday for four sessions: legs and glutes get their own day, chest and back share one
    assert set(placed) == {"2026-12-14", "2026-12-16", "2026-12-18"}
    assert sorted(placed.values()) == ["chest+back", "glutes", "legs"] and plan["unscheduled"] == []


def test_usual_running_weekdays_count_when_the_week_has_no_run_plan():
    from backend.analytics.run_plan import run_days

    db = _db()
    for i, d in enumerate([date(2026, 12, 1), date(2026, 12, 8), date(2026, 12, 3), date(2026, 12, 10), date(2026, 12, 4)]):
        db.add(Activity(garmin_activity_id=50 + i, activity_name="Carrera", original_name="Carrera", activity_type="RUNNING",
                        start_time_local=datetime(d.year, d.month, d.day, 6, 0), duration_seconds=1500))
    db.commit()
    assert run_days(db, date(2026, 12, 14), {}) == {date(2026, 12, 15), date(2026, 12, 17)}  # Tue and Thu, not a one-off Friday


def test_combined_day_is_one_session_not_two_routines():
    from backend.workouts.combine import pick_main

    def ex(key, action="HOLD"):
        return {"exercise_key": key, "suggestion": {"action": action}, "skipped_last_time": False}

    chest = [ex(k) for k in ("BARBELL_BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", "BODY_WEIGHT_DIP", "PEC_DECK",
                             "TRICEPS_PRESSDOWN", "DUMBBELL_LATERAL_RAISE", "KNEE_TO_CHEST")]
    back = [ex(k) for k in ("REVERSE_GRIP_PULLDOWN", "V_GRIP_CABLE_ROW", "SINGLE_ARM_CABLE_ROW", "REVERSE_PEC_DECK",
                            "BARBELL_BICEPS_CURL", "KNEE_TO_CHEST", "WEIGHTED_PULL_UP")]
    assert [e["exercise_key"] for e in pick_main(chest, "chest")] == [
        "BARBELL_BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", "TRICEPS_PRESSDOWN"]
    assert [e["exercise_key"] for e in pick_main(back, "back")] == [
        "REVERSE_GRIP_PULLDOWN", "V_GRIP_CABLE_ROW", "BARBELL_BICEPS_CURL"]


def test_coach_reinforces_recovers_what_was_left_out_and_rotates():
    from backend.analytics.plan import get_today_plan
    from backend.database.models import Exercise, ExerciseMetadata, ExerciseSet, StrengthExercise, StrengthWorkout
    from backend.workouts import coach

    db = _db()
    groups = {"BARBELL_BENCH_PRESS": "Chest", "V_GRIP_CABLE_ROW": "Back", "BARBELL_BICEPS_CURL": "Biceps",
              "DUMBBELL_HAMMER_CURL": "Biceps", "TRICEPS_PRESSDOWN": "Triceps", "MILITARY_PRESS": "Shoulders",
              "PULL_UP": "Back"}
    ids = {}
    for key, g in groups.items():
        ex = Exercise(name=key, display_name=key, default_category=key)
        ex.metadata_info = ExerciseMetadata(muscle_group=g)
        db.add(ex)
        db.flush()
        ids[key] = ex.id

    def session(n, day, split, keys):
        act = Activity(garmin_activity_id=n, activity_name=split, original_name=split, activity_type="STRENGTH_TRAINING",
                       workout_split=split, start_time_local=datetime(day.year, day.month, day.day, 7), duration_seconds=3600)
        act.strength = StrengthWorkout()
        for order, key in enumerate(keys):
            se = StrengthExercise(exercise_id=ids[key], order_in_workout=order)
            se.sets = [ExerciseSet(set_order=i + 1, weight_kg=40, reps=10) for i in range(3)]
            act.strength.exercises.append(se)
        db.add(act)

    for w in range(1, 4):  # three earlier weeks with everything
        day = date(2026, 12, 14) - timedelta(weeks=w)
        session(w * 10, day, "chest", ["BARBELL_BENCH_PRESS", "TRICEPS_PRESSDOWN", "MILITARY_PRESS"])
        session(w * 10 + 1, day + timedelta(days=2), "back", ["V_GRIP_CABLE_ROW", "BARBELL_BICEPS_CURL", "DUMBBELL_HAMMER_CURL", "PULL_UP"])
    session(1, date(2026, 12, 14), "chest+back", ["BARBELL_BENCH_PRESS", "V_GRIP_CABLE_ROW"])  # Monday, no arms
    db.commit()
    wed = date(2026, 12, 16)

    picked = [se.exercise.name for se in coach.refuerzo(db, wed)]
    assert "MILITARY_PRESS" in picked and "TRICEPS_PRESSDOWN" in picked and "PULL_UP" not in picked and len(picked) <= 6
    assert picked.index("MILITARY_PRESS") < 3  # what has nothing this week goes first
    left = {groups[se.exercise.name] for se in coach.missed(db, wed, ["BARBELL_BENCH_PRESS"])}
    assert left == {"Biceps", "Triceps"}  # at most two
    plan = get_today_plan(db, wed, "extra")["plan"]
    assert plan["label"] == "Refuerzo" and plan["exercises"] and all(e["added"] for e in plan["exercises"])
    # rotation: the same answer all block long, and it changes between blocks
    a = coach.rotation(db, wed, ["BARBELL_BICEPS_CURL"])
    b = coach.rotation(db, wed + timedelta(days=coach.ROTATE_DAYS), ["BARBELL_BICEPS_CURL"])
    assert bool(a) != bool(b)


def test_arms_go_last_and_superset_only_when_one_of_them_can_move():
    from backend.garmin.workout_push import arrange_workout
    from backend.workouts.arrange import order_session

    def ex(key, group):
        return {"exercise_key": key, "muscle_group": group, "suggestion": {"action": "HOLD"}}

    plan = order_session([ex("BARBELL_BENCH_PRESS", "Chest"), ex("TRICEPS_PRESSDOWN", "Triceps"),
                          ex("LAT_PULLDOWN", "Back"), ex("BARBELL_BICEPS_CURL", "Biceps")])
    assert [e["exercise_key"] for e in plan] == ["BARBELL_BENCH_PRESS", "LAT_PULLDOWN", "TRICEPS_PRESSDOWN", "BARBELL_BICEPS_CURL"]
    assert [bool(e["superset"]) for e in plan] == [False, False, True, True]
    two_machines = order_session([ex("TRICEPS_PRESSDOWN", "Triceps"), ex("CABLE_CURL", "Biceps")])
    assert not any(e["superset"] for e in two_machines)

    def step(cat, key, kind="interval"):
        return {"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": kind}, "category": cat, "exerciseName": key,
                "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": 10.0}

    def group(cat, key, n):
        return {"type": "RepeatGroupDTO", "numberOfIterations": n, "workoutSteps": [
            step(cat, key), {"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": "rest"}}]}

    workout = {"workoutName": "Pecho + Espalda", "workoutSegments": [{"workoutSteps": [
        group("BENCH_PRESS", "BARBELL_BENCH_PRESS", 3), group("TRICEPS_EXTENSION", "TRICEPS_PRESSDOWN", 3),
        group("PULL_UP", "LAT_PULLDOWN", 3), group("CURL", "BARBELL_BICEPS_CURL", 2)]}]}
    assert arrange_workout(workout, plan) == ["TRICEPS_PRESSDOWN", "BARBELL_BICEPS_CURL"]
    steps = workout["workoutSegments"][0]["workoutSteps"]
    names = [[s.get("exerciseName") for s in g["workoutSteps"] if s.get("exerciseName")] for g in steps]
    assert names == [["BARBELL_BENCH_PRESS"], ["LAT_PULLDOWN"], ["TRICEPS_PRESSDOWN", "BARBELL_BICEPS_CURL"]]
    assert steps[-1]["numberOfIterations"] == 3 and len(steps[-1]["workoutSteps"]) == 3  # one rest after both


def test_a_run_cut_short_counts_as_tiring():
    from backend.running.effort import History, analyze, planned_meters
    from backend.database.models import RunningActivity

    session = {"steps": [{"end": "distance", "value": 1000}, {"repeat": 2, "steps": [{"end": "distance", "value": 1900}]}]}
    assert planned_meters(session) == 4800
    assert planned_meters({"steps": [{"end": "time", "value": 600}]}) is None

    def run(meters):
        a = Activity(id=1, garmin_activity_id=1, activity_name="Easy Run", activity_type="RUNNING",
                     start_time_local=datetime(2026, 12, 15, 11), duration_seconds=1500, average_hr=140, max_hr=170,
                     aerobic_te=2.4)
        a.running = RunningActivity(distance_meters=meters, average_pace_sec_km=490)
        return analyze(a, History([]), {"kind": "easy", "distance_m": 4800.0})

    assert run(4800)["effort"] == "easy" and run(4500)["effort"] == "easy"
    assert run(4000)["effort"] == "moderate"
    short = run(3000)
    assert short["effort"] == "hard" and "3.0 of the 4.8 km" in short["reasons"][0]
