"""Tired days must not keep cutting the loads week after week (245 -> 235 -> 225 ...)."""

from datetime import date

from backend.analytics.run_plan import apply_running_context, load_score
from backend.recommendations.engine import build_suggestion
from backend.running.workout_text import infer_kind, kind_from_saved, parse_week


def _s(d, w, reps, fatigue=None):
    out = {"date": d, "weight": w, "reps_at_top": reps, "sets": [{"weight": w, "reps": r} for r in reps],
           "working_sets": len(reps), "warmup_sets": 0, "volume": w * sum(reps)}
    if fatigue:
        out["fatigue"] = fatigue
    return out


HEAVY = {"score": 5, "level": "heavy", "label": "Very tired", "notes": ["hard run yesterday"]}
TIRED = {"score": 2, "level": "fatigued", "label": "Tired", "notes": ["hard run yesterday"]}
FRESH = {"score": 0, "level": "fresh", "label": "Fresh", "notes": []}


def _plan(sessions, ctx, inc=10):
    sug = build_suggestion(sessions, inc)
    return apply_running_context(sug, ctx, sessions[0]["weight"], sessions[0]["reps_at_top"])


def test_heavy_fatigue_twice_in_a_row_does_not_compound():
    # hip thrust: 245 fresh, then two tired days the app made lighter
    sessions = [_s("2026-11-18", 235, [10, 10, 10, 8], "heavy"), _s("2026-11-11", 245, [11, 10, 9, 8])]
    out = _plan(sessions, HEAVY)
    assert out["working_weight"] == 245
    assert out["suggested_weight"] == 225  # ~10% under the WORKING weight (score 5), in 10 lb steps
    sessions = [_s("2026-11-25", 225, [10, 10, 10, 10], "heavy")] + sessions
    out = _plan(sessions, HEAVY)
    assert out["suggested_weight"] == 225  # same cut from 245 again, never 225 - 20


def test_fresh_day_after_tired_days_goes_back_to_working_weight():
    sessions = [_s("2026-11-18", 235, [10, 10, 10, 8], "heavy"), _s("2026-11-11", 245, [11, 10, 9, 8])]
    out = _plan(sessions, FRESH)
    assert out["suggested_weight"] >= 245
    assert any("lighter day because of fatigue" in r for r in out["reasons"])


def test_tired_day_holds_working_weight():
    sessions = [_s("2026-11-11", 240, [10, 10, 10, 10], "fatigued"), _s("2026-11-04", 250, [12, 12, 12, 12])]
    out = _plan(sessions, TIRED)
    assert out["action"] == "HOLD" and out["suggested_weight"] == 250


def test_fatigue_day_that_was_just_as_strong_still_counts():
    # a tired day where he still matched/beat his best is real data, not a dip
    sessions = [_s("2026-11-18", 250, [12, 12, 12, 12], "heavy"), _s("2026-11-11", 250, [11, 11, 10, 10])]
    out = _plan(sessions, FRESH)
    assert out["action"] == "INCREASE_WEIGHT" and out["suggested_weight"] == 260


def test_held_reps_on_tired_days_are_not_a_stall():
    sessions = [_s("2026-11-18", 100, [10, 9, 8], "fatigued"), _s("2026-11-11", 100, [10, 9, 8], "fatigued"),
                _s("2026-11-04", 100, [10, 10, 8])]
    out = build_suggestion(sessions, 5)
    assert out["action"] != "DELOAD"


def test_untagged_history_behaves_as_before():
    sessions = [_s("2026-10-19", 100, [10, 9, 8]), _s("2026-10-12", 100, [10, 9, 8]), _s("2026-10-05", 100, [10, 10, 8])]
    out = build_suggestion(sessions, 5)
    assert out["action"] == "DELOAD" and out["suggested_weight"] == 90  # ~10% back in 5 lb steps


def test_recovery_data_counts_for_upper_body_but_runs_do_not():
    w = {"readiness_score": 20, "recovery_hours": 40, "baseline": {}}
    runs = {date(2026, 11, 19): {"kind": "easy", "label": "Easy run", "hard": True, "source": "done", "effort": "hard"}}
    assert load_score(runs, date(2026, 11, 20), "chest", None)["score"] == 0
    assert load_score(runs, date(2026, 11, 20), "chest", w)["level"] == "fatigued"
    assert load_score(runs, date(2026, 11, 20), "legs", None)["score"] == 2


def test_carrera_is_spanish_for_run_not_a_race():
    sessions = parse_week("Jueves 20/11 Carrera Corta\n- Correr 3 km\n\nDomingo 23/11 Carrera Larga\n- Correr 5 km\n", date(2026, 11, 17))
    assert len(sessions) == 2
    kinds = [infer_kind(s) for s in sessions]
    assert "race" not in kinds
    assert kind_from_saved("Carrera Larga", {"distance_km": 3.5, "steps": []}) == "easy"
    assert kind_from_saved("Carrera Larga", {"distance_km": 16, "steps": []}) == "long"
    assert kind_from_saved("Media maratón Bogotá", {"distance_km": 21.1, "steps": []}) == "race"
    assert kind_from_saved("Carrera intermedia", {"distance_km": 5, "steps": []}) == "easy"


def test_recovery_clock_reached_zero_means_recovered():
    from backend.garmin.wellness import readiness_fields
    f = readiness_fields([{"score": 70, "recoveryTime": 2400, "recoveryTimeChangePhrase": "REACHED_ZERO",
                           "acwrFactorFeedback": "POOR", "acwrFactorPercent": 30, "timestampLocal": "2026-11-20T06:00:00"}])
    assert f["recovery_minutes"] == 0 and f["acwr_feedback"] == "POOR"


def test_late_night_row_without_sleep_loses_to_yesterday(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.database.models import Base, DailyWellness
    from backend.garmin.wellness import latest_wellness

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(DailyWellness(day=date(2026, 11, 19), readiness_score=40, sleep_seconds=6 * 3600))
    db.add(DailyWellness(day=date(2026, 11, 20), resting_hr=50))
    db.commit()
    assert latest_wellness(db, date(2026, 11, 20)).day == date(2026, 11, 19)
    db.query(DailyWellness).filter(DailyWellness.day == date(2026, 11, 20)).update({"readiness_score": 80})
    db.commit()
    assert latest_wellness(db, date(2026, 11, 20)).day == date(2026, 11, 20)


def test_garmin_training_load_and_short_sleep_are_flags():
    from backend.analytics.run_plan import _recovery_flags
    flags = _recovery_flags({"acwr_feedback": "VERY_POOR", "sleep_hours": 6.2, "baseline": {"sleep_seconds": 8 * 3600}})
    assert "slept less than usual" in flags and any("training load" in f for f in flags)


# ------------------------------------------------------------------ breaks and full history
def test_four_weeks_without_chest_starts_lighter():
    # bench press 130 x 8-8-6 on Oct 19, back on Nov 20 (32 days)
    sessions = [_s("2026-10-19", 130, [8, 8, 6]), _s("2026-10-14", 130, [6, 7, 6]), _s("2026-10-06", 130, [8, 8, 7])]
    out = build_suggestion(sessions, 10, today=date(2026, 11, 20))
    assert out["action"] == "DELOAD"
    assert out["suggested_weight"] == 120  # ~10% of 130 = 13 lb -> one 10 lb step
    assert out["comeback"]["days_off"] == 32
    assert "weeks without this exercise" in out["reasons"][0]


def test_longer_breaks_start_even_lighter():
    sessions = [_s("2026-08-01", 100, [10, 10, 10])]
    assert build_suggestion(sessions, 5, today=date(2026, 10, 1))["suggested_weight"] == 80   # 61 days -> 80%
    assert build_suggestion(sessions, 5, today=date(2026, 12, 1))["suggested_weight"] == 70   # 122 days -> 70%


def test_two_or_three_weeks_off_holds_instead_of_increasing():
    sessions = [_s("2026-11-01", 100, [12, 12, 12]), _s("2026-10-25", 100, [11, 11, 10])]
    assert build_suggestion(sessions, 5, today=date(2026, 11, 4))["suggested_weight"] == 105  # normal
    out = build_suggestion(sessions, 5, today=date(2026, 11, 20))                              # 19 days
    assert out["action"] == "HOLD" and out["suggested_weight"] == 100


def test_after_the_comeback_session_climbs_back_fast():
    long_hist = [_s("2026-11-20", 120, [10, 10, 10]), _s("2026-10-19", 130, [8, 8, 6]), _s("2026-10-06", 130, [8, 8, 7])]
    out = build_suggestion(long_hist[:1] + long_hist[1:], 10, today=date(2026, 11, 27), long_history=long_hist)
    assert out["action"] == "INCREASE_WEIGHT" and out["suggested_weight"] == 130  # straight back (120 + 2 steps, capped at 130)
    assert out["comeback"]["ramp_back_to"] == 130
    # from a bigger drop it climbs two steps at a time, not straight back to the old weight
    long_hist = [_s("2026-11-20", 110, [10, 10, 10]), _s("2026-10-01", 150, [8, 8, 8])]
    out = build_suggestion(long_hist, 10, today=date(2026, 11, 27), long_history=long_hist)
    assert out["suggested_weight"] == 130
    # still hard at the comeback weight: hold it
    long_hist = [_s("2026-11-20", 110, [6, 5, 5]), _s("2026-10-01", 150, [8, 8, 8])]
    out = build_suggestion(long_hist, 10, today=date(2026, 11, 27), long_history=long_hist)
    assert out["suggested_weight"] == 110 and out["action"] == "HOLD"


def test_full_history_gives_max_min_and_best():
    long_hist = [_s("2026-11-11", 240, [10, 10]), _s("2026-07-01", 250, [12, 12]), _s("2026-03-01", 150, [8, 8])]
    out = build_suggestion(long_hist[:1], 10, today=date(2026, 11, 13), long_history=long_hist)
    at = out["history"]["all_time"]
    assert at["max_weight"] == 250 and at["min_weight"] == 150 and at["sessions"] == 3
    assert at["first_date"] == "2026-03-01"


def test_six_month_best_brings_weight_back_up_even_outside_two_months():
    long_hist = [_s("2026-11-11", 240, [12, 12, 11]), _s("2026-11-04", 240, [11, 11, 11]), _s("2026-07-01", 250, [10, 10, 10])]
    out = build_suggestion(long_hist[:2], 10, today=date(2026, 11, 13), long_history=long_hist)
    assert out["action"] == "INCREASE_WEIGHT" and out["suggested_weight"] == 250


def test_fatigue_dip_comparison_restarts_after_a_break():
    # comeback session was lighter AND on a tired day: it is real detraining, not a dip to ignore
    sessions = [_s("2026-11-20", 110, [10, 10, 10], "fatigued"), _s("2026-10-01", 130, [8, 8, 8])]
    out = build_suggestion(sessions, 10, today=date(2026, 11, 24), long_history=sessions)
    assert out["working_weight"] == 110


# ------------------------------------------------------------------ recovery over several days
def test_several_bad_nights_add_fatigue_even_if_last_night_was_ok():
    from backend.analytics.run_plan import _trend_flags, _wellness_points
    recent = [{"sleep_hours": 7.0, "hrv_last_night": 40, "resting_hr": 56, "body_battery_wake": 45},
              {"sleep_hours": 5.2, "hrv_last_night": 39, "resting_hr": 57, "body_battery_wake": 30},
              {"sleep_hours": 5.5, "hrv_last_night": 41, "resting_hr": 56, "body_battery_wake": 35},
              {"sleep_hours": 6.5, "hrv_last_night": 40, "resting_hr": 55, "body_battery_wake": 50}]
    w = {"readiness_score": 60, "sleep_hours": 7.0, "baseline": {"hrv_last_night": 50, "resting_hr": 51, "sleep_seconds": 7.5 * 3600},
         "recent": recent}
    flags = _trend_flags(w)
    assert len(flags) >= 3
    pts, notes = _wellness_points(w)
    assert pts >= 1 and any("several" in n for n in notes)


def test_one_bad_night_is_not_a_trend():
    from backend.analytics.run_plan import _trend_flags
    recent = [{"sleep_hours": 5.0}, {"sleep_hours": 7.5}, {"sleep_hours": 7.8}]
    assert _trend_flags({"recent": recent, "baseline": {"sleep_seconds": 7.5 * 3600}}) == []


# ------------------------------------------------------------------ end to end with stored sessions
def _db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.database.models import Base
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _gym(db, gid, when, split, exercises):
    from backend.database.models import Activity, ExerciseSet, StrengthExercise, StrengthWorkout
    from backend.workouts.catalog import get_or_create_exercise
    act = Activity(garmin_activity_id=gid, activity_name=split, activity_type="STRENGTH_TRAINING",
                   start_time_local=when, workout_split=split)
    db.add(act)
    db.flush()
    w = StrengthWorkout(activity_id=act.id, total_volume_kg=0, total_sets_count=0)
    db.add(w)
    db.flush()
    for i, (key, group, weight, reps) in enumerate(exercises):
        ex = get_or_create_exercise(db, key, key, muscle_group=group)
        se = StrengthExercise(workout_id=w.id, exercise_id=ex.id, order_in_workout=i + 1, best_weight_kg=weight,
                              max_reps=max(reps), total_active_sets=len(reps), total_volume_kg=weight * sum(reps))
        for n, r in enumerate(reps):
            se.sets.append(ExerciseSet(set_order=n + 1, set_type="ACTIVE", reps=r, weight_kg=weight))
        db.add(se)
    db.commit()


def test_chest_after_a_month_off_end_to_end():
    from datetime import datetime

    from backend.analytics.plan import get_today_plan
    db = _db()
    for k, d in enumerate([6, 14, 19]):
        _gym(db, 10 + k, datetime(2026, 10, d, 18), "chest", [("BARBELL_BENCH_PRESS", "Chest", 130, [8, 8, 7, 6])])
    plan = get_today_plan(db, date(2026, 11, 20), "chest")["plan"]
    bench = plan["exercises"][0]["suggestion"]
    assert bench["suggested_weight"] == 120 and bench["comeback"]["days_off"] == 32
    assert bench["history"]["all_time"]["max_weight"] == 130


def test_glutes_the_day_after_legs_counts_the_shared_muscles():
    from datetime import datetime

    from backend.analytics.plan import get_today_plan
    db = _db()
    _gym(db, 1, datetime(2026, 11, 11, 18), "glutes", [("GLUTE_BRIDGE", "Legs", 245, [11, 10, 9, 8])])
    _gym(db, 2, datetime(2026, 11, 19, 18), "legs", [("LEG_PRESS", "Legs", 250, [12, 12, 12, 12])])
    load = get_today_plan(db, date(2026, 11, 20), "glutes")["plan"]["load_context"]
    assert any("already trained yesterday" in n for n in load["notes"])
    assert load["level"] == "caution"
    chest_load = get_today_plan(db, date(2026, 11, 20), "chest")["plan"]["load_context"]
    assert not any("yesterday" in n for n in chest_load["notes"])



# ------------------------------------------------------------------ bigger cuts and the empty bar
def test_very_tired_cuts_more_than_one_step():
    sessions = [_s("2026-11-04", 250, [12, 12, 12, 12])]
    base = build_suggestion(sessions, 10, today=date(2026, 11, 6))
    very = apply_running_context(base, {"score": 6, "level": "heavy", "label": "", "notes": ["x"]}, 250, [12])
    assert very["suggested_weight"] == 210  # ~15% of 250 = 37.5 -> 4 steps of 10


def test_barbell_lifts_never_go_under_the_empty_bar():
    from backend.workouts.increments import min_weight
    assert min_weight("BARBELL_BENCH_PRESS") == min_weight("BARBELL_SIFF_SQUAT") == min_weight("BARBELL_DEADLIFT") == 45
    assert min_weight("DUMBBELL_REVERSE_LUNGE_TO_HIGH_KNEE_AND_PRESS") == 45
    assert min_weight("PEC_DECK") == 0
    squat = [_s("2026-11-18", 55, [12, 12, 12])]
    heavy = {"score": 5, "level": "heavy", "label": "", "notes": ["x"]}
    out = apply_running_context(build_suggestion(squat, 10, today=date(2026, 11, 20), min_w=45), heavy, 55, [12])
    assert out["suggested_weight"] == 45
    # a long break from the bar alone stays at the bar
    out = build_suggestion([_s("2026-06-01", 50, [10, 10])], 10, today=date(2026, 11, 20), min_w=45)
    assert out["suggested_weight"] == 45 and any("empty bar" in r for r in out["reasons"])


# ------------------------------------------------------------------ dropping exercises only when everything is heavy
def _ex(key, action="ADD_REPS"):
    return {"exercise_key": key, "name": key, "skipped_last_time": False,
            "suggestion": {"action": action, "suggested_weight": 100.0, "reasons": [], "suggested_reps": "10"}}


def test_trim_only_when_very_tired():
    from backend.analytics.plan import trim_for_fatigue
    six = [_ex(f"E{i}") for i in range(6)]
    assert trim_for_fatigue(six, {"level": "fatigued", "score": 3}) is False
    assert all(e["suggestion"]["action"] != "SKIP" for e in six)
    assert trim_for_fatigue(six, {"level": "heavy", "score": 4}) is False
    assert [e["suggestion"]["action"] for e in six][-2:] == ["SKIP", "SKIP"] and six[3]["suggestion"]["action"] != "SKIP"
    many = [_ex(f"E{i}") for i in range(6)]
    assert trim_for_fatigue(many, {"level": "heavy", "score": 7}) is True  # rest suggested
    assert [e["suggestion"]["action"] == "SKIP" for e in many] == [False, False, False, True, True, True]
    three = [_ex(f"E{i}") for i in range(3)]
    trim_for_fatigue(three, {"level": "heavy", "score": 4})
    assert all(e["suggestion"]["action"] != "SKIP" for e in three)  # the main lifts always stay


def test_skipped_exercise_leaves_the_watch_and_comes_back_next_time():
    import json
    from datetime import date

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import backend.garmin.workout_push as wp
    from backend.database.models import Base, GarminWorkoutPush

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    def step(order, cat, name, w):
        return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": "interval"},
                "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": 10.0, "category": cat,
                "exerciseName": name, "weightValue": w, "weightUnit": {"unitKey": "pound"}, "description": None}

    def rest(order):
        return {"type": "ExecutableStepDTO", "stepOrder": order, "stepType": {"stepTypeKey": "rest"},
                "endCondition": {"conditionTypeKey": "time"}, "endConditionValue": 90.0}

    routine = {"workoutId": 7, "workoutName": "Pierna", "workoutSegments": [{"workoutSteps": [
        {"type": "RepeatGroupDTO", "stepOrder": 1, "numberOfIterations": 4,
         "workoutSteps": [step(2, "SQUAT", "LEG_PRESS", 250.0), rest(3)]},
        {"type": "RepeatGroupDTO", "stepOrder": 4, "numberOfIterations": 3,
         "workoutSteps": [step(5, "LEG_CURL", "LEG_CURL", 100.0), rest(6)]},
    ]}]}

    class G:
        def __init__(self):
            self.saved = json.loads(json.dumps(routine))

        def get_workouts(self, a, b):
            return [{"workoutId": 7, "workoutName": "Pierna", "sportType": {"sportTypeKey": "strength_training"}}]

        def get_workout_by_id(self, wid):
            return json.loads(json.dumps(self.saved))

        def update_workout(self, wid, w):
            self.saved = json.loads(json.dumps(w))

        def schedule_workout(self, wid, day):
            return {"workoutScheduleId": 1}

        def get_scheduled_workouts(self, *a, **k):
            return []

    def plan(skip, day="2026-11-23"):
        exs = [
            {"exercise_key": "LEG_PRESS", "name": "Leg Press", "skipped_last_time": False,
             "last": {"weight": 250, "reps_at_top": [10] * 4},
             "suggestion": {"action": "HOLD", "suggested_weight": 250.0, "suggested_sets": 4, "suggested_reps": "10"}},
            {"exercise_key": "LEG_CURL", "name": "Leg Curl", "skipped_last_time": False,
             "last": {"weight": 100, "reps_at_top": [10] * 3},
             "suggestion": {"action": "SKIP" if skip else "HOLD", "suggested_weight": 0.0 if skip else 100.0,
                            "suggested_sets": 3, "suggested_reps": "10", "fatigue_skip": skip}},
        ]
        return {"week": [{"date": day, "gym": {"split": "legs", "status": "suggested"}}],
                "selected_split": "legs", "plan": {"exercises": exs, "load_context": {}}}

    g = G()
    orig = wp.get_today_plan
    try:
        wp.get_today_plan = lambda db, d, split=None: plan(True)
        r = wp.push_session(db, g, date(2026, 11, 23))
        assert r["auto_removed"] == ["LEG_CURL"]
        names = [s.get("exerciseName") for grp in g.saved["workoutSegments"][0]["workoutSteps"] for s in grp.get("workoutSteps", [])]
        assert "LEG_CURL" not in names
        wp.get_today_plan = lambda db, d, split=None: plan(False, d.isoformat())
        wp.push_session(db, g, date(2026, 11, 30))
        names = [s.get("exerciseName") for grp in g.saved["workoutSegments"][0]["workoutSteps"] for s in grp.get("workoutSteps", [])]
        assert "LEG_CURL" in names  # back in the routine
    finally:
        wp.get_today_plan = orig
    assert db.query(GarminWorkoutPush).count() == 2
