"""WhatsApp summaries: one run (km by km / intervals) and the week with the coach's data."""

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Activity, Base, RunningActivity, RunningSplit
from backend.running.export import activity_text, week_text


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _run(db, gid, when, laps, name="Carrera"):
    m = sum(l[0] for l in laps)
    sec = sum(l[0] * l[1] / 1000 for l in laps)
    a = Activity(garmin_activity_id=gid, activity_name=name, activity_type="RUNNING", start_time_local=when,
                 duration_seconds=sec, moving_duration_seconds=sec, average_hr=150, max_hr=176)
    db.add(a)
    db.flush()
    r = RunningActivity(activity_id=a.id, distance_meters=m, average_speed_mps=m / sec, average_pace_sec_km=sec / (m / 1000))
    db.add(r)
    db.flush()
    for j, (dm, p, h) in enumerate(laps):
        db.add(RunningSplit(running_activity_id=r.id, lap_index=j, distance_meters=dm, duration_seconds=p * dm / 1000,
                            pace_sec_km=p, average_hr=h, max_hr=h + 5))
    db.commit()
    return a


def test_easy_run_goes_km_by_km(db):
    a = _run(db, 1, datetime(2026, 11, 19, 7), [(1000, 405, 141), (1000, 350, 167), (1000, 366, 173)], "Carrera Corta")
    t = activity_text(db, a.id)
    assert "*Carrera Corta*" in t and "3.00 km" in t and "Km 2 · 5:50/km · 167 ppm" in t


def test_intervals_list_each_rep_and_recovery(db):
    laps = [(1500, 470, 135)] + sum([[(400, 250, 165), (200, 520, 140)] for _ in range(5)], []) + [(1000, 480, 138)]
    a = _run(db, 2, datetime(2026, 11, 20, 7), laps, "Series")
    t = activity_text(db, a.id)
    assert "Calentamiento: 1.50 km" in t and "5) 400 m en 1:40 (4:10/km)" in t and "↳ rec 200 m" in t
    assert "Promedio series: 4:10/km" in t and "Enfriamiento" in t


def test_week_has_every_run_and_coach_data(db):
    _run(db, 1, datetime(2026, 11, 17, 7), [(1000, 438, 136), (1000, 390, 158)])
    _run(db, 2, datetime(2026, 11, 19, 7), [(1000, 405, 141), (1000, 350, 167), (1000, 366, 173)])
    _run(db, 3, datetime(2026, 11, 24, 7), [(1000, 400, 150)])  # next week: not included
    w = week_text(db, date(2026, 11, 20))
    assert w["runs"] == 2 and w["start"] == "2026-11-16"
    t = w["text"]
    assert "2 carreras" in t and "Datos para la entrenadora" in t and "Ritmo más rápido: 5:50/km" in t
    assert "Km por zona de FC" in t
    assert week_text(db, date(2026, 12, 2))["text"].endswith("Sin carreras esta semana.")
