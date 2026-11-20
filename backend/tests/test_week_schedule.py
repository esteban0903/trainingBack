"""Fixed training week: Monday..Sunday each with a split or rest (instead of the rolling rotation)."""

from datetime import date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.analytics.plan import get_schedule, get_today_plan, set_schedule
from backend.database.models import Base

WEEK = ["chest", "legs", None, "back", "glutes", "shoulders", None]  # Mon..Sun


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_schedule_saves_and_clears(db):
    assert get_schedule(db) is None
    set_schedule(db, WEEK)
    db.commit()
    assert get_schedule(db) == WEEK
    set_schedule(db, [None] * 7)
    db.commit()
    assert get_schedule(db) is None
    with pytest.raises(ValueError):
        set_schedule(db, ["chest"] * 6)
    with pytest.raises(ValueError):
        set_schedule(db, ["nope"] + [None] * 6)


def test_today_follows_the_weekday_including_weekends(db):
    set_schedule(db, WEEK)
    db.commit()
    sat = get_today_plan(db, date(2026, 11, 21))       # Saturday -> shoulders
    assert sat["mode"] == "schedule" and sat["suggested_split"] == "shoulders"
    wed = get_today_plan(db, date(2026, 11, 18))       # Wednesday -> rest
    assert wed["suggested_split"] is None and wed["rest_day"] and wed["plan"] is None
    # he can still pick a session on a rest day
    assert get_today_plan(db, date(2026, 11, 18), "legs")["selected_split"] == "legs"
    mon = get_today_plan(db, date(2026, 11, 16))       # from Monday the whole week is ahead
    week = {d["weekday"]: (d["gym"] or {}).get("split") for d in mon["week"]}
    assert week == {"Mon": "chest", "Tue": "legs", "Wed": None, "Thu": "back", "Fri": "glutes", "Sat": "shoulders", "Sun": None}
    assert sat["total_splits"] == 5


def test_without_schedule_the_rotation_still_works(db):
    p = get_today_plan(db, date(2026, 11, 20))
    assert p["mode"] == "rotation" and p["suggested_split"] is not None


def test_schedule_api():
    from backend.api.router import router
    from backend.database.session import get_db

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: Session()
    c = TestClient(app)
    assert c.get("/api/settings/schedule").json()["schedule"] is None
    assert c.put("/api/settings/schedule", json={"schedule": WEEK}).json()["schedule"] == WEEK
    assert c.put("/api/settings/schedule", json={"schedule": ["x"] * 7}).status_code == 400
    assert c.put("/api/settings/schedule", json={"schedule": None}).json()["schedule"] is None
