"""Run effort vs the runner's own history, Garmin wellness, and their effect on gym loads."""

import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.activities.parser import effort_metrics, fill_effort_metrics
from backend.analytics.run_plan import _wellness_points, get_runs, load_score
from backend.database.models import Activity, Base, DailyWellness, PlannedRun, RunningActivity, RunningSplit
from backend.garmin import wellness as gw
from backend.running.effort import analyze_activity, analyze_many

_gid = [1000]


def run(db, when: datetime, km: float, pace: float, avg_hr: int, max_hr: int, name="Run", laps=None, **extra):
    _gid[0] += 1
    a = Activity(garmin_activity_id=_gid[0], activity_name=name, activity_type="RUNNING", start_time_local=when,
                 duration_seconds=km * pace, moving_duration_seconds=km * pace, average_hr=avg_hr, max_hr=max_hr, **extra)
    db.add(a)
    db.flush()
    r = RunningActivity(activity_id=a.id, distance_meters=km * 1000, average_speed_mps=1000 / pace, average_pace_sec_km=pace)
    for i, (dist, lp) in enumerate(laps or [], start=1):
        r.splits.append(RunningSplit(lap_index=i, distance_meters=dist, duration_seconds=dist / 1000 * lp, pace_sec_km=lp))
    db.add(r)
    db.commit()
    return a


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    # 3 months of usual running: ~7 km at 5:40/km, HR ~150, max seen 192
    start = datetime(2026, 7, 20, 6, 30)
    for i in range(24):
        run(s, start + timedelta(days=4 * i), 6.5 + (i % 3), 340 + (i % 4) * 3, 148 + (i % 5), 170 + (i % 3) * 8 + (4 if i == 5 else 0))
    yield s
    s.close()


def test_usual_run_is_easy(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 146, 168)
    res = analyze_activity(db, a)
    assert res["effort"] == "easy" and res["type"] == "easy"
    assert any("usually average" in r for r in res["reasons"])


def test_fast_high_hr_run_is_hard(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 10.0, 290, 175, 190)
    res = analyze_activity(db, a)
    assert res["effort"] == "hard"
    assert any("faster than your usual" in r for r in res["reasons"])
    assert any("higher than" in r for r in res["reasons"])


def test_intervals_from_laps(db):
    laps = [(1000, 360)] + [(400, 250), (200, 420)] * 4 + [(1000, 380)]
    a = run(db, datetime(2026, 10, 21, 6, 30), 5.2, 330, 160, 186, laps=laps)
    res = analyze_activity(db, a)
    assert res["type"] == "intervals"
    assert any("Fast/slow laps" in r for r in res["reasons"])


def test_garmin_training_effect_and_rpe_drive_the_verdict(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 150, 170,
            aerobic_te=4.2, anaerobic_te=2.9, training_load=210.0,
            metrics_json=json.dumps({"trainingEffectLabel": "VO2MAX", "directWorkoutRpe": 80}))
    res = analyze_activity(db, a)
    assert res["effort"] == "hard" and res["data_source"] == "garmin"
    assert any("main benefit: VO2 max" in r for r in res["reasons"])
    assert any("8/10" in r for r in res["reasons"])


def test_planned_repeats_mark_intervals(db):
    d = date(2026, 10, 21)
    db.add(PlannedRun(run_date=d, kind="intervals", title="Series",
                      workout_json=json.dumps({"steps": [{"repeat": 3, "steps": []}]})))
    db.commit()
    a = run(db, datetime(2026, 10, 21, 6, 30), 6.0, 330, 158, 184)
    res = analyze_activity(db, a)
    assert res["type"] == "intervals" and res["planned"]["title"] == "Series"


def test_spanish_default_name_carrera_is_not_a_race(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 146, 168, name="Bogotá, D.C. - Carrera")
    assert analyze_activity(db, a)["type"] != "race"


def test_gym_uses_real_effort_of_done_runs(db):
    # planned as a long run, but what he actually ran was his usual easy run
    db.add(PlannedRun(run_date=date(2026, 10, 21), kind="long"))
    db.commit()
    run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 146, 168)
    runs = get_runs(db, date(2026, 10, 20), date(2026, 10, 23), today=date(2026, 10, 22))
    entry = runs[date(2026, 10, 21)]
    assert entry["source"] == "done" and entry["effort"] == "easy"
    assert load_score(runs, date(2026, 10, 22), "legs")["level"] == "fresh"  # the plan said long, his body said easy

    run(db, datetime(2026, 10, 24, 6, 30), 10.0, 290, 175, 190)
    runs = get_runs(db, date(2026, 10, 23), date(2026, 10, 26), today=date(2026, 10, 25))
    assert runs[date(2026, 10, 24)]["effort"] == "hard"
    ls = load_score(runs, date(2026, 10, 25), "legs")
    assert ls["level"] == "fatigued" and "hard for you" in ls["notes"][0]


def test_analyze_many_compares_each_run_with_its_past(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 146, 168)
    b = run(db, datetime(2026, 10, 22, 6, 30), 10.0, 290, 175, 190)
    res = analyze_many(db, [b, a])
    assert res[a.id]["effort"] == "easy" and res[b.id]["effort"] == "hard"


# ------------------------------------------------------------------ Garmin metrics + wellness
def test_effort_metrics_from_garmin_summary():
    raw = {"aerobicTrainingEffect": 3.4, "anaerobicTrainingEffect": 1.2, "activityTrainingLoad": 118.6,
           "trainingEffectLabel": "TEMPO", "hrTimeInZone_4": 600, "directWorkoutRpe": 60, "somethingElse": 1}
    m = effort_metrics(raw)
    assert (m["aerobic_te"], m["anaerobic_te"], m["training_load"]) == (3.4, 1.2, 118.6)
    extra = json.loads(m["metrics_json"])
    assert extra == {"trainingEffectLabel": "TEMPO", "hrTimeInZone_4": 600, "directWorkoutRpe": 60}
    assert effort_metrics({})["metrics_json"] is None


def test_backfill_only_fills_missing(db):
    a = run(db, datetime(2026, 10, 21, 6, 30), 7.0, 345, 146, 168, aerobic_te=2.0)
    assert fill_effort_metrics(a, {"aerobicTrainingEffect": 3.9, "activityTrainingLoad": 90}) is True
    assert a.aerobic_te == 2.0 and a.training_load == 90
    assert fill_effort_metrics(a, {"activityTrainingLoad": 120}) is False


def test_wellness_parsers():
    r = gw.readiness_fields([
        {"score": 71, "level": "HIGH", "recoveryTime": 300, "timestampLocal": "2026-10-24T06:00:00.0", "sleepScore": 80},
        {"score": 38, "level": "LOW", "recoveryTime": 2400, "timestampLocal": "2026-10-24T19:00:00.0",
         "feedbackShort": "RECOVERING"},
    ])
    assert r["readiness_score"] == 38 and r["recovery_minutes"] == 2400 and r["readiness_level"] == "LOW"
    assert gw.sleep_fields({"dailySleepDTO": {"sleepTimeSeconds": 25200, "sleepScores": {"overall": {"value": 82}}}}) == \
        {"sleep_seconds": 25200, "sleep_score": 82}
    assert gw.hrv_fields({"hrvSummary": {"lastNightAvg": 48, "weeklyAvg": 55, "status": "UNBALANCED"}})["hrv_status"] == "UNBALANCED"
    assert gw.hrv_fields(None) == {"hrv_last_night": None, "hrv_weekly_avg": None, "hrv_status": None}
    assert gw.readiness_fields([]) == {}


class FakeWellnessClient:
    def get_training_readiness(self, d):
        return [{"score": 30, "level": "LOW", "recoveryTime": 2500, "timestampLocal": f"{d}T07:00:00.0"}]

    def get_sleep_data(self, d):
        return {"dailySleepDTO": {"sleepTimeSeconds": 20000, "sleepScores": {"overall": {"value": 55}}}}

    def get_hrv_data(self, d):
        raise RuntimeError("no HRV on this watch")

    def get_user_summary(self, d):
        return {"restingHeartRate": 52}


def test_sync_wellness_and_readiness_lowers_leg_loads(db):
    stored = gw.sync_wellness(db, FakeWellnessClient(), date(2026, 10, 24), days=2)
    assert set(stored) == {"2026-10-24", "2026-10-23"}
    w = gw.wellness_dict(gw.latest_wellness(db, date(2026, 10, 25)))
    assert w["readiness_score"] == 30 and w["recovery_hours"] == 42 and w["resting_hr"] == 52 and w["hrv_status"] is None
    pts, notes = _wellness_points(w)
    assert pts == 2 and any("Training Readiness 30" in n for n in notes)
    ls = load_score({}, date(2026, 10, 25), "legs", w)
    assert ls["level"] == "fatigued"
    assert load_score({}, date(2026, 10, 25), "chest", w)["score"] == 0
    assert db.query(DailyWellness).count() == 2


def test_recent_effort_endpoint_and_calendar_chip(db):
    from backend.analytics.run_plan import planned_sessions_by_day
    from backend.api.router import recent_run_effort

    run(db, datetime(2026, 10, 22, 6, 30), 10.0, 290, 175, 190)
    out = recent_run_effort(limit=3, db=db)
    assert len(out["runs"]) == 3 and out["runs"][0]["effort"] == "hard"
    assert out["latest_gym_impact"]["level"] in ("fatigued", "heavy")

    db.add(PlannedRun(run_date=date(2026, 10, 28), kind="intervals", title="Series",
                      workout_json=json.dumps({"title": "Series", "distance_km": 6.2, "steps": []})))
    db.add(PlannedRun(run_date=date(2026, 10, 29), kind="easy"))  # no pasted session: not shown
    db.commit()
    chips = planned_sessions_by_day(db, date(2026, 10, 26), date(2026, 11, 1), today=date(2026, 10, 24))
    assert list(chips) == ["2026-10-28"] and chips["2026-10-28"]["title"] == "Series" and chips["2026-10-28"]["sent"] is False
