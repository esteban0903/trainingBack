"""HR / pace targets for runs from his own data."""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Activity, Base, DailyWellness, PlannedRun, RunningActivity, RunningSplit
from backend.running import targets as T
from backend.running.workout_text import parse_week

TODAY = date(2026, 11, 20)  # Friday


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _run(db, gid, when, km, pace, hr, hr_max, splits=None):
    a = Activity(garmin_activity_id=gid, activity_name="Carrera", activity_type="RUNNING", start_time_local=when,
                 duration_seconds=km * pace, moving_duration_seconds=km * pace, average_hr=hr, max_hr=hr_max)
    db.add(a)
    db.flush()
    r = RunningActivity(activity_id=a.id, distance_meters=km * 1000, average_speed_mps=1000 / pace, average_pace_sec_km=pace)
    db.add(r)
    db.flush()
    for i, (sp, shr) in enumerate(splits or [(pace, hr)] * int(km)):
        db.add(RunningSplit(running_activity_id=r.id, lap_index=i, distance_meters=1000, duration_seconds=sp,
                            pace_sec_km=sp, average_hr=shr))
    db.commit()


def _history(db, n=30, start=TODAY - timedelta(days=60)):
    # pace gets faster as HR goes up: ~ 7:30 @ 140, 6:30 @ 160
    for i in range(n):
        d = datetime.combine(start + timedelta(days=i * 2), datetime.min.time()) + timedelta(hours=7)
        splits = [(450 - 3 * (h - 140), h) for h in (138, 142, 146, 150, 155, 160)]
        _run(db, 100 + i, d, 6, 430, 148, 178 if i % 5 else 180, splits)


def test_fit_pace_hr_needs_a_real_relation():
    pts = [(140 + i, 450 - 3 * i) for i in range(15)]
    f = T.fit_pace_hr(pts)
    assert f and f["b"] < 0 and f["r2"] > 0.9
    assert T.fit_pace_hr([(140, 450)] * 5) is None


def test_easy_tuesday_gives_hr_and_pace(db):
    _history(db)
    tue = date(2026, 11, 24)
    t = T.run_targets(db, tue, today=TODAY)
    assert t["type"] == "easy" and t["from_pattern"]
    assert 130 <= t["hr"]["low"] < t["hr"]["high"] <= 160
    assert t["pace"]["fast"] < t["pace"]["slow"]
    assert t["mode"] == "both" and "bpm" in t["summary"] and "/km" in t["summary"]


def test_thursday_intervals_have_fast_reps_and_recoveries(db):
    _history(db)
    thu = date(2026, 11, 26)
    t = T.run_targets(db, thu, today=TODAY)
    assert t["base_type"] == "intervals"
    assert t["type"] == "intervals" and t["work"]["pace"]["fast"] < t["pace"]["fast"]
    assert t["recovery"]["hr"]["high"] < t["work"]["hr"]["low"]


def test_coming_back_turns_intervals_into_easy_with_strides(db):
    _history(db, n=4, start=TODAY - timedelta(days=12))  # few runs lately
    t = T.run_targets(db, date(2026, 11, 26), today=TODAY)
    assert t["type"] == "easy" and t["strides"] and any("base" in n for n in t["notes"])


def test_tired_today_downgrades_hard_sessions(db):
    _history(db)
    db.add(DailyWellness(day=date(2026, 11, 26), readiness_score=15, recovery_minutes=48 * 60, sleep_seconds=5 * 3600))
    db.commit()
    t = T.run_targets(db, date(2026, 11, 26), today=TODAY)
    assert t["type"] == "easy" and any("Tired today" in n for n in t["notes"])


def test_switch_off_and_pattern(db):
    _history(db)
    assert T.get_enabled(db)
    T.set_settings(db, enabled=False)
    assert T.targets_between(db, TODAY, TODAY + timedelta(days=6)) == []
    T.set_settings(db, enabled=True, pattern={0: "easy", 1: None, 6: "long"})
    assert T.get_pattern(db) == {0: "easy", 6: "long"}
    with pytest.raises(ValueError):
        T.set_settings(db, pattern={2: "sprint"})


def test_targets_fill_only_empty_steps(db):
    _history(db)
    text = "Jueves 26/11 Series\n- Calentamiento 10 min\n- 6x\n  - Correr 400 m\n  - Recuperar 200 m\n- Enfriamiento 10 min @Z1"
    s = parse_week(text, TODAY)[0]
    db.add(PlannedRun(run_date=date(2026, 11, 26), kind="intervals", title="Series"))
    db.commit()
    t = T.run_targets(db, date(2026, 11, 26), today=TODAY)
    n = T.apply_to_session(s, t)
    warm, rep, cool = s.steps
    assert warm.targets[0].kind == "hr"
    assert rep.steps[0].targets[0].kind == "pace" and rep.steps[1].targets[0].kind == "hr"
    assert cool.targets[0].kind == "hr_zone"  # his own target stays
    assert n == 3
