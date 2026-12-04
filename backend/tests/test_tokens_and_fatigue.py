"""Garmin tokens shared through the database, stricter leg-day fatigue rules and the stale-data warning."""

import base64
import json
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.analytics.plan import data_status
from backend.analytics.run_plan import apply_running_context, load_score
from backend.database.models import Base, SyncLog
from backend.garmin.token_store import keep_saved, restore_from_db, save_to_db


@pytest.fixture
def factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _token(iat, tag):
    body = base64.urlsafe_b64encode(json.dumps({"iat": iat}).encode()).decode().rstrip("=")
    return json.dumps({"di_token": f"h.{body}.s", "di_refresh_token": tag, "di_client_id": "c"})


def test_newest_tokens_win(factory, tmp_path):
    f = tmp_path / "garmin_tokens.json"
    f.write_text(_token(100, "env"))
    assert save_to_db(f, factory)
    f.write_text(_token(200, "renewed"))
    assert save_to_db(f, factory)
    # a cold instance starts again from the old env token: the database one replaces it
    f.write_text(_token(100, "env"))
    assert not save_to_db(f, factory)
    assert restore_from_db(f, factory)
    assert json.loads(f.read_text())["di_refresh_token"] == "renewed"
    assert not restore_from_db(f, factory)  # already up to date


def test_unreadable_file_is_never_saved(factory, tmp_path):
    f = tmp_path / "garmin_tokens.json"
    f.write_text("not json")
    assert not save_to_db(f, factory)


def test_renewal_is_saved_at_once(factory, tmp_path, monkeypatch):
    f = tmp_path / "garmin_tokens.json"
    saved = []
    monkeypatch.setattr("backend.garmin.token_store.save_to_db", lambda p: saved.append(p.read_text()))

    class Inner:
        def dump(self, target):
            f.write_text(_token(300, "fresh"))

    class Client:
        client = Inner()

    c = Client()
    keep_saved(c, f)
    c.client.dump(str(f))
    assert json.loads(saved[0])["di_refresh_token"] == "fresh"


DAY = date(2026, 12, 4)


def _long(days):
    return {DAY + timedelta(days=days): {"kind": "easy", "label": "Easy run", "hard": False,
                                         "source": "planned", "week_long": True}}


def test_long_run_in_two_days_plus_volume_jump_holds_leg_day():
    assert load_score(_long(2), DAY, "glutes")["level"] == "caution"
    ctx = load_score(_long(2), DAY, "glutes", volume=1.33)
    assert ctx["level"] == "fatigued"
    assert load_score(_long(2), DAY, "chest", volume=1.33)["level"] == "fresh"
    assert load_score({}, DAY, "glutes", volume=1.2)["level"] == "fresh"


def test_rough_night_blocks_progression_on_leg_day_only():
    w = {"body_battery_wake": 54, "baseline": {"body_battery_wake": 95}}
    assert load_score({}, DAY, "legs", w)["level"] == "fatigued"
    assert load_score({}, DAY, "chest", w)["level"] == "caution"


def _sug(sets):
    return {"action": "ADD_REPS", "suggested_weight": 100.0, "suggested_reps": "10-12", "suggested_sets": sets,
            "reasons": [], "increment": 5.0}


def test_tired_legs_lose_sets_single_leg_first():
    ctx = load_score(_long(2), DAY, "glutes", volume=1.33)
    hip = apply_running_context(_sug(4), ctx, 100, [12, 11, 10], "GLUTE_BRIDGE")
    lunge = apply_running_context(_sug(3), ctx, 100, [12, 11, 10], "DUMBBELL_REVERSE_LUNGE")
    dead = apply_running_context(_sug(3), ctx, 100, [12, 11, 10], "BARBELL_DEADLIFT")
    assert (hip["action"], hip["suggested_sets"]) == ("HOLD", 3)
    assert lunge["suggested_sets"] == 2
    assert dead["suggested_sets"] == 3
    assert hip["running_adjustment"]["changed"]


def test_upper_body_keeps_its_sets():
    w = {"readiness_score": 20}
    ctx = load_score({}, DAY, "chest", w)
    assert ctx["level"] == "fatigued"
    assert apply_running_context(_sug(4), ctx, 100, [12, 11, 10], "PEC_DECK")["suggested_sets"] == 4


def test_data_status(factory):
    now = datetime(2026, 12, 4, 20, 0)
    with factory() as db:
        assert not data_status(db, now)["stale"]  # never synced: nothing to warn about yet
        db.add(SyncLog(sync_start=now - timedelta(hours=5), sync_end=now - timedelta(hours=5), status="SUCCESS"))
        db.commit()
        assert not data_status(db, now)["stale"]
        assert data_status(db, now + timedelta(hours=30))["stale"]
        db.add(SyncLog(sync_start=now, sync_end=now, status="FAILED", message="secret detail"))
        db.commit()
        out = data_status(db, now)
        assert out["stale"] and out["last_sync_failed"] and "secret" not in json.dumps(out)
