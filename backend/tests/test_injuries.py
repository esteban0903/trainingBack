"""Body-map injuries: starting phase, check-ins, effect on the day's exercises and the API."""

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database.models import Base
from backend.injuries import protocol as P
from backend.injuries.zones import ZONES, REGION_VIEW, movement_patterns, zone_impact

TODAY = date(2026, 11, 20)


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_every_zone_has_a_known_region_and_patterns_exist():
    for k, z in ZONES.items():
        assert z["region"] in REGION_VIEW, k
        assert z["sides"] in ("lr", "mid")
        assert all(1 <= v <= 3 for v in z["impact"].values())


def test_distal_biceps_hits_curls_and_pulls_not_squats():
    curl = movement_patterns("BARBELL_BICEPS_CURL", "Biceps")
    pull = movement_patterns("REVERSE_GRIP_PULLDOWN", "Back")
    squat = movement_patterns("BARBELL_SIFF_SQUAT", "Legs")
    bench = movement_patterns("BARBELL_BENCH_PRESS", "Chest")
    assert zone_impact("biceps_distal", curl) == 3
    assert zone_impact("biceps_distal", pull) == 3
    assert zone_impact("biceps_distal", bench) == 1
    assert zone_impact("biceps_distal", squat) == 0
    assert zone_impact("knee_front", squat) == 3


def test_starting_phase_depends_on_pain_type_and_severity(db):
    sore = P.create_injury(db, "quad_belly", "left", "soreness", "mild", TODAY)
    sharp = P.create_injury(db, "hamstring_belly", "right", "sharp", "strong", TODAY)
    assert sore.phase == 3 and sore.next_checkin == TODAY + timedelta(days=2) and not sore.see_professional
    assert sharp.phase == 0 and sharp.see_professional
    with pytest.raises(ValueError):
        P.create_injury(db, "quad_belly", None, "soreness", "mild", TODAY)  # side required
    mid = P.create_injury(db, "lower_back", "left", "tightness", "moderate", TODAY)
    assert mid.side is None  # midline zone


def test_checkins_move_the_plan(db):
    inj = P.create_injury(db, "biceps_distal", "left", "sharp", "moderate", TODAY)
    assert inj.phase == 0
    P.checkin(db, inj, "better", TODAY + timedelta(days=7))
    assert inj.phase == 1 and inj.next_checkin == TODAY + timedelta(days=11)
    P.checkin(db, inj, "worse", TODAY + timedelta(days=11))
    assert inj.phase == 0 and inj.next_checkin == TODAY + timedelta(days=14)
    P.checkin(db, inj, "same", TODAY + timedelta(days=14))
    P.checkin(db, inj, "same", TODAY + timedelta(days=18))
    assert inj.see_professional and inj.phase == 0
    P.checkin(db, inj, "healed", TODAY + timedelta(days=22))
    assert inj.status == "active" and inj.phase == 3  # one easy confirmation phase first
    P.checkin(db, inj, "healed", TODAY + timedelta(days=26))
    assert inj.status == "resolved" and inj.next_checkin is None
    assert len(inj.checkins) == 6


def test_exercise_effect_by_phase(db):
    inj = P.create_injury(db, "biceps_distal", "left", "sharp", "moderate", TODAY)  # phase 0
    curl = P.exercise_effect([inj], "BARBELL_BICEPS_CURL", "Biceps")
    bench = P.exercise_effect([inj], "BARBELL_BENCH_PRESS", "Chest")
    squat = P.exercise_effect([inj], "BARBELL_SIFF_SQUAT", "Legs")
    assert curl["skip"] and not bench["skip"] and bench["factor"] == 0.70 and squat is None
    inj.phase = 2
    assert P.exercise_effect([inj], "BARBELL_BICEPS_CURL", "Biceps")["factor"] == 0.60
    inj.phase = 3
    assert P.exercise_effect([inj], "BARBELL_BENCH_PRESS", "Chest") is None  # back to normal


def test_adjust_suggestion_skip_and_percent(db):
    inj = P.create_injury(db, "biceps_distal", "left", "sharp", "moderate", TODAY)
    sug = {"action": "ADD_REPS", "headline": "", "suggested_weight": 130.0, "suggested_sets": 4, "suggested_reps": "8",
           "reasons": ["x"], "increment": 10.0, "working_weight": 130.0}
    out = P.adjust_for_injuries(sug, P.exercise_effect([inj], "BARBELL_BENCH_PRESS", "Chest"), "BARBELL_BENCH_PRESS")
    assert out["action"] == "DELOAD" and out["suggested_weight"] == 90  # ~70% of 130 in 10 lb steps
    assert out["injury_adjustment"]["label"] == "Lower biceps (just above the elbow) (left)"
    out = P.adjust_for_injuries(sug, P.exercise_effect([inj], "BARBELL_BICEPS_CURL", "Biceps"), "BARBELL_BICEPS_CURL")
    assert out["action"] == "SKIP"
    # never under the empty bar
    low = dict(sug, suggested_weight=50.0, working_weight=50.0)
    out = P.adjust_for_injuries(low, P.exercise_effect([inj], "BARBELL_BENCH_PRESS", "Chest"), "BARBELL_BENCH_PRESS")
    assert out["suggested_weight"] == 45


def test_running_advice_for_leg_zones(db):
    knee = P.create_injury(db, "knee_front", "right", "joint", "moderate", TODAY)
    assert "Pause running" in P.running_advice(knee)
    arm = P.create_injury(db, "triceps_belly", "right", "soreness", "mild", TODAY)
    assert P.running_advice(arm) is None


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


def test_plan_skips_and_lightens_with_an_active_injury(db):
    from backend.analytics.plan import get_today_plan
    for k, d in enumerate([6, 13]):
        _gym(db, 10 + k, datetime(2026, 11, d, 18), "chest",
             [("BARBELL_BENCH_PRESS", "Chest", 130, [8, 8, 7]), ("BARBELL_BICEPS_CURL", "Biceps", 55, [10, 10, 9])])
    P.create_injury(db, "biceps_distal", "left", "sharp", "moderate", date(2026, 11, 18))
    db.commit()
    plan = get_today_plan(db, TODAY, "chest")["plan"]
    by = {e["exercise_key"]: e["suggestion"] for e in plan["exercises"]}
    assert by["BARBELL_BICEPS_CURL"]["action"] == "SKIP"
    assert by["BARBELL_BENCH_PRESS"]["suggested_weight"] == 90
    assert plan["load_context"]["injuries"][0]["phase_label"] == "Rest the area"


def test_sessions_done_while_injured_do_not_lower_the_working_weight(db):
    from backend.analytics.plan import get_today_plan
    _gym(db, 1, datetime(2026, 10, 30, 18), "chest", [("BARBELL_BENCH_PRESS", "Chest", 130, [8, 8, 8])])
    _gym(db, 2, datetime(2026, 11, 6, 18), "chest", [("BARBELL_BENCH_PRESS", "Chest", 100, [10, 10, 10])])
    inj = P.create_injury(db, "chest", "left", "soreness", "strong", date(2026, 11, 4))
    P.checkin(db, inj, "healed", date(2026, 11, 8))
    P.checkin(db, inj, "healed", date(2026, 11, 12))
    db.commit()
    bench = get_today_plan(db, date(2026, 11, 13), "chest")["plan"]["exercises"][0]["suggestion"]
    assert bench["working_weight"] == 130


def test_injury_api_flow(db):
    from backend.api.router import router
    from backend.database.session import get_db
    from fastapi import FastAPI

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: Session()
    c = TestClient(app)
    cat = c.get("/api/injuries/catalog").json()
    assert {p["key"] for p in cat["pain_types"]} >= {"soreness", "swelling", "sharp"}
    r = c.post("/api/injuries", json={"zone": "knee_front", "side": "right", "pain_type": "joint", "severity": "mild"})
    assert r.status_code == 200, r.text
    inj = r.json()
    assert inj["phase"] == 2 and inj["running"]
    assert c.post("/api/injuries", json={"zone": "nope", "side": "right", "pain_type": "joint", "severity": "mild"}).status_code == 400
    data = c.post(f"/api/injuries/{inj['id']}/checkin", json={"answer": "better"}).json()
    assert data["active"][0]["phase"] == 3
    data = c.post(f"/api/injuries/{inj['id']}/resolve").json()
    assert data["active"] == [] and data["resolved"][0]["status"] == "resolved"
    assert c.delete(f"/api/injuries/{inj['id']}").json()["resolved"] == []


def test_elbow_crease_is_its_own_zone():
    assert ZONES["elbow_crease"]["region"] == "biceps"
    row = movement_patterns("SINGLE_ARM_CABLE_ROW", "Back")
    assert zone_impact("elbow_crease", row) == 3 and zone_impact("biceps_distal", row) == 2


def test_injury_logged_late_keeps_its_start_date(db):
    inj = P.create_injury(db, "elbow_crease", "right", "sharp", "mild", TODAY, started_on=date(2026, 10, 20))
    assert inj.started_on == date(2026, 10, 20) and inj.next_checkin == TODAY + timedelta(days=5)
    assert inj.phase == 3  # sharp + mild starts at "light", but 4+ weeks already passed and it's mild now
    strong = P.create_injury(db, "elbow_crease", "left", "sharp", "strong", TODAY, started_on=date(2026, 10, 20))
    assert strong.phase == 0  # still strong today: no shortcut
    with pytest.raises(ValueError):
        P.create_injury(db, "elbow_crease", "right", "sharp", "mild", TODAY, started_on=TODAY + timedelta(days=1))


def test_new_specific_spots_exist():
    for k in ("ac_joint", "pec_tendon", "hand", "patellar_tendon", "shin_inner", "ankle_outer", "ankle_inner",
              "neck_back", "si_joint", "piriformis", "plantar", "elbow_crease"):
        assert k in ZONES
    squat = movement_patterns("BARBELL_SIFF_SQUAT", "Legs")
    assert zone_impact("patellar_tendon", squat) == 3
