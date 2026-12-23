"""Pounds labelled as kilos, one-leg reps, HR zones from the threshold, sick/sore days and the weekly summary."""

import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.activities.parser import parse_strength_workout
from backend.analytics import day_status
from backend.analytics.plan import get_today_plan, set_auto, set_schedule
from backend.analytics.week_report import week_report
from backend.database.models import Activity, AppMeta, Base, PlannedRun, RunningActivity, RunningSplit
from backend.garmin.workout_push import count_one_leg, to_pounds
from backend.recommendations.engine import build_suggestion
from backend.running import targets as T
from backend.running.auto_plan import collect
from backend.workouts.units import pounds_not_grams, reps_per_leg, weight_slips

MON = date(2026, 12, 21)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, autoflush=False)()
    yield s
    s.close()


def _sets(name, grams, reps=(10, 10, 10)):
    return [{"setType": "ACTIVE", "duration": 40, "repetitionCount": r, "weight": grams,
             "exercises": [{"name": name, "category": "BENCH_PRESS"}]} for r in reps]


_gid = iter(range(1000, 9999))


def _gym(db, day, sets, name="Pecho", split="chest"):
    a = Activity(garmin_activity_id=next(_gid), activity_name=name, original_name=name, activity_type="STRENGTH_TRAINING",
                 workout_split=split, start_time_local=datetime.combine(day, datetime.min.time()) + timedelta(hours=18),
                 duration_seconds=3000)
    db.add(a)
    db.flush()
    w = parse_strength_workout(db, a, {"exerciseSets": sets})
    db.add(w)
    db.commit()
    return w


def _run(db, day, km, hr=146, pace=440):
    a = Activity(garmin_activity_id=next(_gid), activity_name="Carrera", activity_type="RUNNING", duration_seconds=km * pace,
                 start_time_local=datetime.combine(day, datetime.min.time()) + timedelta(hours=6), average_hr=hr, max_hr=hr + 15)
    db.add(a)
    db.flush()
    r = RunningActivity(activity_id=a.id, distance_meters=km * 1000, average_pace_sec_km=pace)
    db.add(r)
    db.flush()
    for i in range(int(km)):
        db.add(RunningSplit(running_activity_id=r.id, lap_index=i, distance_meters=1000, duration_seconds=pace,
                            pace_sec_km=pace, average_hr=hr))
    db.commit()


# ---------------------------------------------------------------- weights
def test_real_grams_stay_grams_and_mislabelled_pounds_are_not_multiplied(db):
    first = _gym(db, date(2026, 12, 9), _sets("BARBELL_BENCH_PRESS", 43062.0))
    assert first.exercises[0].best_weight_kg == 95
    second = _gym(db, date(2026, 12, 16), _sets("BARBELL_BENCH_PRESS", 95000.0))
    assert second.exercises[0].best_weight_kg == 95


def test_real_kilos_are_still_converted_when_his_history_says_so():
    # 40 kg on a kilo machine where he usually does 88 lb
    assert not pounds_not_grams([40000.0], [(40000.0, 88.0)])
    assert pounds_not_grams([95000.0], [(95000.0, 95.0)])
    assert not pounds_not_grams([43062.0, 95000.0], [(95000.0, 95.0)])  # one real-gram weight: the file is in grams
    assert pounds_not_grams([95000.0], [], date(2026, 12, 20)) and not pounds_not_grams([95000.0], [], date(2025, 5, 1))


def _step(v, unit, name="LEG_PRESS", reps=12):
    return {"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": "interval"}, "exerciseName": name, "category": "SQUAT",
            "weightValue": v, "weightUnit": {"unitKey": unit}, "endCondition": {"conditionTypeKey": "reps"}, "endConditionValue": reps}


def test_saved_workouts_get_their_pound_label_back():
    wrong = {"workoutSegments": [{"workoutSteps": [_step(119.999, "kilogram"), _step(249.999, "kilogram")]}]}
    to_pounds(wrong)
    steps = wrong["workoutSegments"][0]["workoutSteps"]
    assert [s["weightValue"] for s in steps] == [120, 250] and steps[0]["weightUnit"]["unitKey"] == "pound"
    real = {"workoutSegments": [{"workoutSteps": [_step(20.0, "kilogram")]}]}
    to_pounds(real)
    assert real["workoutSegments"][0]["workoutSteps"][0]["weightValue"] == 44


def test_impossible_jumps_are_ignored():
    assert weight_slips([551.2, 260, 250, 250]) == 1
    assert weight_slips([551.2, 551.2, 250, 250, 260]) == 2
    assert weight_slips([110, 95, 95, 100]) == 0 and weight_slips([551, 250]) == 0


def test_next_weight_never_jumps_far_over_the_last_month():
    def s(day, w, reps):
        return {"date": day, "weight": w, "reps_at_top": reps, "sets": [{"weight": w, "reps": r} for r in reps],
                "working_sets": len(reps), "warmup_sets": 0, "volume": 0, "fatigue": None}
    rows = [s("2026-12-16", 95, [8, 8, 8]), s("2026-12-09", 95, [8, 8, 8]), s("2026-10-19", 130, [8, 8, 6]), s("2026-10-12", 130, [8, 8, 7])]
    out = build_suggestion(rows, 10, today=date(2026, 12, 25), long_history=rows)
    assert 95 <= out["suggested_weight"] <= 105


# ---------------------------------------------------------------- one leg
def test_both_legs_added_up_become_the_reps_of_one(db):
    assert reps_per_leg("STEP_CLIMB", 20) == 10 and reps_per_leg("STEP_CLIMB", 8) == 8
    assert reps_per_leg("BARBELL_BENCH_PRESS", 20) == 20
    w = _gym(db, date(2026, 12, 9), _sets("STEP_CLIMB", 10206.0, (16, 16)), "Gluteo", "glutes")
    assert [s.reps for s in w.exercises[0].sets] == [8, 8]
    wk = {"workoutSegments": [{"workoutSteps": [_step(20, "pound", "STEP_CLIMB", 16), _step(20, "pound", "LEG_PRESS", 16)]}]}
    count_one_leg(wk)
    assert [s["endConditionValue"] for s in wk["workoutSegments"][0]["workoutSteps"]] == [8, 16]


# ---------------------------------------------------------------- heart rate
def test_zones_come_from_the_threshold(db):
    for i in range(12):
        _run(db, MON - timedelta(days=30 - 2 * i), 3)
    db.add(AppMeta(key=T.THRESHOLD_KEY, value=json.dumps({"hr": 183})))
    db.commit()
    p = T.runner_profile(db, MON)
    lo, hi = T.zone(p, "easy")
    assert 140 <= lo and hi <= 165
    assert T.zone(p, "easy")[1] <= T.zone(p, "medium")[0] + 1 <= T.zone(p, "tempo")[0]


def test_easy_is_never_below_what_he_can_run():
    p = {"threshold": None, "hr_max": 178.0, "hr_rest": 47.0, "easy_floor": 140}
    lo, hi = T.zone(p, "easy", down=0.02, cap=0.05)
    assert lo == 140 and hi >= 140 + T.MIN_WIDTH


def test_an_automatic_easy_thursday_is_not_called_intervals(db):
    thu = date.today() + timedelta(days=(3 - date.today().weekday()) % 7)
    db.add(PlannedRun(run_date=thu, kind="easy", title="Carrera Suave", workout_json=json.dumps({"auto": True, "steps": []})))
    db.commit()
    assert T.run_targets(db, thu)["base_type"] == "easy"


# ---------------------------------------------------------------- sick / sore
def test_sick_day_is_off_and_its_session_moves(db):
    for i, (n, s) in enumerate((("Pecho", "chest"), ("Pierna", "legs"))):
        _gym(db, MON - timedelta(days=7 - 2 * i), _sets("BARBELL_BENCH_PRESS", 43062.0), n, s)
    set_schedule(db, ["chest", None, "legs", None, "back", None, None])
    set_auto(db, True)
    db.commit()
    before = get_today_plan(db, MON)
    assert before["suggested_split"]
    day_status.set_status(db, MON, "sick")
    after = get_today_plan(db, MON)
    assert after["suggested_split"] is None and after["day_status"] == "sick" and after["rest_day"]
    assert any(d["gym"] for d in after["week"] if d["date"] > MON.isoformat())
    day_status.set_status(db, MON, None)
    assert get_today_plan(db, MON)["suggested_split"] == before["suggested_split"]


def test_sore_makes_the_day_lighter(db):
    _gym(db, MON - timedelta(days=7), _sets("BARBELL_BENCH_PRESS", 43062.0))
    fresh = get_today_plan(db, MON, "chest")["plan"]["load_context"]["score"]
    day_status.set_status(db, MON, "sore")
    ctx = get_today_plan(db, MON, "chest")["plan"]["load_context"]
    assert ctx["score"] >= fresh + 2 and "you feel sore today" in ctx["notes"]


def test_a_sick_day_is_not_a_skipped_run(db):
    steps = json.dumps({"steps": [{"type": "interval", "end": "distance", "value": 3000}]})
    for i in (7, 5, 3):
        day = MON - timedelta(days=i)
        db.add(PlannedRun(run_date=day, kind="easy", workout_json=steps))
        if i != 3:
            _run(db, day, 3)
    db.commit()
    assert collect(db, MON)["adherence"] < 0.8
    day_status.set_status(db, MON - timedelta(days=3), "sick")
    assert collect(db, MON)["adherence"] == 1


# ---------------------------------------------------------------- weekly summary
def test_week_report(db):
    _gym(db, MON - timedelta(days=7), _sets("BARBELL_BENCH_PRESS", 43062.0))
    _gym(db, MON, _sets("BARBELL_BENCH_PRESS", 47627.0))
    _run(db, MON + timedelta(days=1), 3)
    db.add(PlannedRun(run_date=MON + timedelta(days=1), kind="easy", workout_json=json.dumps({"distance_km": 3.0, "steps": []})))
    db.add(PlannedRun(run_date=MON + timedelta(days=3), kind="easy", workout_json=json.dumps({"distance_km": 2.0, "steps": []})))
    db.commit()
    r = week_report(db, MON, today=MON + timedelta(days=4))
    assert r["gym"]["done"] == 1 and r["progress"][0]["weight_change"] == 10 and r["progress"][0]["up"]
    assert r["running"]["km"] == 3 and r["running"]["planned_km"] == 5
    assert [d["state"] for d in r["running"]["days"]] == ["done", "missed"]


def test_a_strange_weight_is_announced_in_the_plan(db):
    for i, g in ((21, 43062.0), (14, 43062.0), (7, 45359.0)):
        _gym(db, MON - timedelta(days=i), _sets("BARBELL_BENCH_PRESS", g))
    w = _gym(db, MON - timedelta(days=2), _sets("BARBELL_BENCH_PRESS", 43062.0))
    w.exercises[0].best_weight_kg = 209.4
    db.commit()
    ex = get_today_plan(db, MON, "chest")["plan"]["exercises"][0]
    assert ex["weight_alert"] == [{"date": (MON - timedelta(days=2)).isoformat(), "weight": 209.4}]
    assert ex["suggestion"]["suggested_weight"] <= 110


def test_marking_sick_takes_gym_and_run_off_the_watch(db, monkeypatch):
    from backend.api import router as R
    from backend.database.models import GarminWorkoutPush
    from backend.running import auto_plan

    class Watch:
        def __init__(self):
            self.gone = []

        def unschedule_workout(self, i):
            self.gone.append(("off", i))

        def delete_workout(self, i):
            self.gone.append(("deleted", i))

    watch = Watch()
    monkeypatch.setattr(R, "local_today", lambda: MON)
    monkeypatch.setattr(R.garmin_service, "mock_mode", False)
    monkeypatch.setattr(R.garmin_service, "_get_client", lambda: watch)
    monkeypatch.setattr(auto_plan, "refresh", lambda *a, **k: {"status": "OK"})
    db.add(PlannedRun(run_date=MON, kind="easy", workout_json="{}", garmin_workout_id=7, garmin_schedule_id=8, sent_at=datetime.now()))
    db.add(GarminWorkoutPush(target_date=MON, split="chest", garmin_workout_id=1, status="SUCCESS", scheduled_workout_id=9))
    db.commit()
    out = R.put_day_status(R.DayStatusPayload(date=MON.isoformat(), status="sick"), db)
    assert out["watch"] == {"gym_removed": 1, "run_removed": True} and "warning" not in out
    assert watch.gone == [("off", 9), ("off", 8), ("deleted", 7)]
    assert db.query(PlannedRun).one().sent_at is None and day_status.status_on(db, MON) == "sick"
    assert R._push_today_run_safely(db)["message"] == "Sick today"


def test_the_week_says_why_each_session_goes_there(db):
    from backend.analytics.run_plan import plan_week

    for i in (1, 3, 6):  # Tue, Thu and the long one on Sunday
        km = 5.0 if i == 6 else 3.0
        db.add(PlannedRun(run_date=MON + timedelta(days=i), kind="long" if i == 6 else "easy", workout_json=json.dumps({"distance_km": km, "steps": []})))
    db.commit()
    last = {"legs": MON - timedelta(days=3), "chest": MON - timedelta(days=5), "back": MON - timedelta(days=5), "glutes": MON}
    week = plan_week(db, MON + timedelta(days=1), ["legs", "chest", "glutes", "back"], {"glutes": MON}, False, last_trained=last, skip_run_days=True)
    wed = week["days"][2]
    assert wed["gym"]["split"] == "legs" and "Friday would be more tiring" in wed["why"][0]
    assert wed["why"][1] == "last done 5 days before"
    assert week["days"][0]["why"] == []


def test_arms_left_out_never_go_on_a_leg_day(db, monkeypatch):
    from backend.analytics import plan as plan_mod

    called = []
    monkeypatch.setattr(plan_mod.coach, "rotation", lambda *a: called.append("rotation") or {})
    monkeypatch.setattr(plan_mod.coach, "missed", lambda *a: called.append("missed") or [])
    day = date(2026, 12, 23)
    for split in ("legs", "glutes"):
        plan_mod._coach(db, {"exercises": [{"exercise_key": "LEG_PRESS"}]}, split, day, day, {})
    assert called == []
    plan_mod._coach(db, {"exercises": [{"exercise_key": "BARBELL_BENCH_PRESS"}]}, "chest+back", day, day, {})
    assert called == ["rotation", "missed"]


def test_changing_today_puts_the_new_session_on_the_watch(db, monkeypatch):
    from backend.api import router
    from backend.garmin import workout_push

    today = date(2026, 12, 23)
    sent, removed = [], []
    result = {"status": "SUCCESS", "workout_name": "Pecho + Espalda"}
    monkeypatch.setattr(router, "local_today", lambda: today)
    monkeypatch.setattr(router, "garmin_service", type("G", (), {"mock_mode": False, "_get_client": lambda self: object()})())
    monkeypatch.setattr(router, "get_today_plan", lambda *a: {"trained_today": []})
    monkeypatch.setattr(workout_push, "unschedule_day", lambda *a: removed.append(1))
    monkeypatch.setattr(router, "push_session", lambda d, c, day: sent.append(day) or dict(result))

    def put(day, splits):
        return router.put_day_plan(router.DayPlanPayload(date=day, splits=splits, sync_watch=True), db)

    out = put("2026-12-23", ["chest", "back"])
    assert out["overrides"]["2026-12-23"] == ["chest", "back"] and out["watch"]["status"] == "SUCCESS" and sent == [today]
    assert put("2026-12-25", ["legs"])["watch"] is None and len(sent) == 1  # another day waits for its morning
    result["status"] = "SKIPPED"
    assert put("2026-12-23", [])["watch"]["status"] == "REMOVED" and removed == [1]

    def broken(*a):
        raise RuntimeError("no Garmin")
    monkeypatch.setattr(router, "push_session", broken)
    out = put("2026-12-23", ["chest"])  # the plan is saved anyway
    assert out["watch"]["status"] == "FAILED" and out["overrides"]["2026-12-23"] == ["chest"]
