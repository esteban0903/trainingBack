"""Pasted running sessions: text format, Garmin workout JSON, run plan + watch sending."""

import json
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.analytics.run_plan import planned_runs_payload, replace_planned_runs
from backend.database.models import Base, PlannedRun
from backend.running import sessions as rs
from backend.running.workout_text import parse_week, session_to_dict, to_garmin_workout

TODAY = date(2026, 10, 24)  # a Saturday

WEEK = """Martes 28/10 · Series
- Calentamiento 10 min @Z2
- Descanso libre
- 3x
  - Correr 100 m @3:40
  - Recuperar 1000 m
- 2x
  - Correr 200 m @3:50-4:00 @150-165ppm
  - Descanso 90 s
- 3x 400 m @4:00
- Enfriamiento 10 min

Jueves · Rodaje
- Correr 40 min

Domingo 2/11 · Largo
- Correr 14 km
"""


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


class FakeGarmin:
    def __init__(self):
        self.uploaded, self.updated, self.scheduled = [], [], []
        self.next_id = 900

    def upload_workout(self, payload):
        self.next_id += 1
        self.uploaded.append(payload)
        return {"workoutId": self.next_id}

    def update_workout(self, wid, payload):
        self.updated.append((wid, payload))

    def schedule_workout(self, wid, day):
        self.scheduled.append((wid, day))
        return {"workoutScheduleId": 5000 + len(self.scheduled)}

    unscheduled: list = []
    deleted: list = []

    def unschedule_workout(self, sid):
        self.unscheduled.append(sid)

    def delete_workout(self, wid):
        self.deleted.append(wid)


# ------------------------------------------------------------------ format
def test_parses_the_week():
    s = [session_to_dict(x) for x in parse_week(WEEK, TODAY)]
    assert [x["date"] for x in s] == ["2026-10-28", "2026-10-29", "2026-11-02"]  # "Jueves" = next Thursday
    assert [x["kind"] for x in s] == ["intervals", "easy", "long"]
    assert all(x["ok"] for x in s)
    series = s[0]["steps"]
    assert series[0]["label"] == "Warm-up 10 min @ HR zone 2"
    assert series[1]["label"] == "Rest until lap"
    assert series[2]["repeat"] == 3 and [c["label"] for c in series[2]["steps"]] == ["Run 100 m @ 3:35-3:45/km", "Recovery 1 km"]
    assert series[3]["steps"][0]["label"] == "Run 200 m @ 3:50-4:00/km + 150-165 bpm"
    assert series[4]["repeat"] == 3 and series[4]["steps"][0]["label"] == "Run 400 m @ 3:55-4:05/km"  # one-liner
    assert s[0]["distance_km"] == pytest.approx(0.3 + 3.0 + 0.4 + 1.2)


@pytest.mark.parametrize("line,label", [
    ("- Calentar 15'", "Warm-up 15 min"),
    ("- Corre 20 minutos @ritmo 4:30", "Run 20 min @ 4:25-4:35/km"),
    ("- caminar 1:30", "Rest 1:30 min"),
    ("- Trote suave 2 km @Z1", "Recovery 2 km @ HR zone 1"),
    ("- 5 km @4:50-5:10", "Run 5 km @ 4:50-5:10/km"),
    ("- Correr 1,5 km", "Run 1.5 km"),
    ("- Warm up 10 min", "Warm-up 10 min"),
    ("- Recuperar sin tiempo", "Recovery until lap"),
])
def test_step_variants(line, label):
    s = session_to_dict(parse_week(f"Lunes 27/10 Test\n{line}", TODAY)[0])
    assert s["ok"], s["errors"]
    assert s["steps"][0]["label"] == label


def test_nested_repeats():
    text = "Viernes 30/10 Piramide\n- 2x\n  - 3x\n    - Correr 200 m\n    - Descanso 30 s\n  - Recuperar 400 m\n- Enfriamiento 5 min\n"
    s = session_to_dict(parse_week(text, TODAY)[0])
    assert s["ok"]
    outer = s["steps"][0]
    assert outer["repeat"] == 2 and outer["steps"][0]["repeat"] == 3
    assert outer["steps"][1]["label"] == "Recovery 400 m"
    assert s["steps"][1]["label"] == "Cool-down 5 min"
    assert s["distance_km"] == pytest.approx(2 * (3 * 0.2 + 0.4))


def test_errors_point_to_the_line():
    text = "Martes 28/10 Series\n- hacer algo raro\n- Correr 3 km @z9\n- 3x\nSin fecha\n- Correr 1 km\n"
    s = [session_to_dict(x) for x in parse_week(text, TODAY)]
    msgs = {e["line"]: e["message"] for e in s[0]["errors"]}
    assert 2 in msgs and "kind of step" in msgs[2]
    assert 3 in msgs and "@z9" in msgs[3]
    assert 4 in msgs and "indented steps" in msgs[4]
    assert not s[1]["ok"] and "needs a date" in s[1]["errors"][0]["message"]


def test_year_rolls_over_and_iso_dates():
    s = parse_week("5/1 · Rodaje\n- Correr 30 min\n2026-12-31 Fin\n- Correr 5 km", TODAY)
    assert s[0].date == date(2027, 1, 5) and s[1].date == date(2026, 12, 31)


# ------------------------------------------------------------------ Garmin JSON
def test_garmin_workout_structure():
    session = parse_week(WEEK, TODAY)[0]
    w = to_garmin_workout(session, "28/10")
    assert w["workoutName"] == "Series 28/10" and w["sportType"]["sportTypeKey"] == "running"
    steps = w["workoutSegments"][0]["workoutSteps"]
    warm, rest, rep = steps[0], steps[1], steps[2]
    assert warm["stepType"]["stepTypeKey"] == "warmup" and warm["endCondition"]["conditionTypeKey"] == "time"
    assert warm["endConditionValue"] == 600 and warm["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert warm["zoneNumber"] == 2
    assert rest["endCondition"]["conditionTypeKey"] == "lap.button"
    assert rep["type"] == "RepeatGroupDTO" and rep["numberOfIterations"] == 3
    run = rep["workoutSteps"][0]
    assert run["endCondition"]["conditionTypeKey"] == "distance" and run["endConditionValue"] == 100
    assert run["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert run["targetValueOne"] < run["targetValueTwo"]  # slower pace (m/s) first
    assert run["targetValueOne"] == pytest.approx(1000 / 225, abs=1e-3)  # 3:45/km
    assert run["childStepId"] == rep["childStepId"]
    dbl = steps[3]["workoutSteps"][0]
    assert dbl["secondaryTargetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert (dbl["secondaryTargetValueOne"], dbl["secondaryTargetValueTwo"]) == (150, 165)
    orders = []

    def walk(ns):
        for n in ns:
            orders.append(n["stepOrder"])
            walk(n.get("workoutSteps", []))
    walk(steps)
    assert orders == list(range(1, len(orders) + 1))


# ------------------------------------------------------------------ save + send
def test_save_send_and_resend(db):
    rows = rs.save_sessions(db, WEEK, TODAY)
    assert len(rows) == 3
    payload = {r["date"]: r for r in planned_runs_payload(db, date(2026, 10, 26), date(2026, 11, 2))}
    assert payload["2026-10-28"]["kind"] == "intervals" and payload["2026-10-28"]["session"]["title"] == "Series"
    assert payload["2026-10-28"]["sent"] is False

    g = FakeGarmin()
    row = rs.send_session(db, g, date(2026, 10, 28))
    assert row.garmin_workout_id == 901 and row.garmin_schedule_id == 5001 and row.sent_at and not row.send_error
    assert g.scheduled == [(901, "2026-10-28")]
    assert g.uploaded[0]["workoutName"] == "Series 28/10"

    # pasting a changed version updates the same Garmin workout and keeps the schedule
    rs.save_sessions(db, WEEK.replace("3x 400 m", "4x 400 m"), TODAY)
    assert db.query(PlannedRun).filter_by(run_date=date(2026, 10, 28)).one().sent_at is None
    rs.send_session(db, g, date(2026, 10, 28))
    assert g.updated and g.updated[0][0] == 901 and len(g.uploaded) == 1 and len(g.scheduled) == 1


def test_errors_save_nothing(db):
    with pytest.raises(ValueError, match="kind of step"):
        rs.save_sessions(db, "Martes 28/10 Series\n- hacer algo raro", TODAY)
    assert db.query(PlannedRun).count() == 0


def test_send_failure_is_recorded(db):
    rs.save_sessions(db, WEEK, TODAY)

    class Broken(FakeGarmin):
        def upload_workout(self, payload):
            raise RuntimeError("Garmin down")

    row = rs.send_session(db, Broken(), date(2026, 10, 29))
    assert row.send_error == "Garmin down" and row.sent_at is None


def test_brush_planner_keeps_pasted_sessions(db):
    rs.save_sessions(db, WEEK, TODAY)
    # the planner page saves kinds only: the pasted session of the 28th must survive, the 29th is cleared
    replace_planned_runs(db, date(2026, 10, 26), date(2026, 11, 1),
                         [{"date": date(2026, 10, 28), "kind": "intervals"}, {"date": date(2026, 10, 30), "kind": "easy"}])
    db.commit()
    by_date = {r.run_date: r for r in db.query(PlannedRun).all()}
    assert by_date[date(2026, 10, 28)].workout_json and by_date[date(2026, 10, 28)].title == "Series"
    assert date(2026, 10, 29) not in by_date
    assert by_date[date(2026, 10, 30)].workout_json is None


def test_auto_send_setting(db):
    assert rs.get_auto_send(db) is False
    rs.set_auto_send(db, True)
    assert rs.get_auto_send(db) is True


def test_duplicate_days_are_rejected():
    out = rs.preview("Martes 28/10 A\n- Correr 5 km\n28/10 B\n- Correr 3 km", TODAY)
    assert not out["ok"] and "only one run per day" in out["sessions"][0]["errors"][-1]["message"]


def test_delete_removes_it_from_the_watch(db):
    rs.save_sessions(db, WEEK, TODAY)
    g = FakeGarmin()
    g.unscheduled, g.deleted = [], []
    row = rs.send_session(db, g, date(2026, 10, 28))
    wid, sid = row.garmin_workout_id, row.garmin_schedule_id
    assert rs.delete_session(db, g, date(2026, 10, 28)) is True
    assert g.unscheduled == [sid] and g.deleted == [wid]
    assert db.query(PlannedRun).filter_by(run_date=date(2026, 10, 28)).first() is None
    assert rs.delete_session(db, g, date(2026, 10, 28)) is False
    # a session that was never sent is only deleted locally
    assert rs.delete_session(db, g, date(2026, 10, 29)) is True and g.deleted == [wid]


def test_delete_tolerates_workouts_already_gone_in_garmin(db):
    rs.save_sessions(db, WEEK, TODAY)
    g = FakeGarmin()
    rs.send_session(db, g, date(2026, 10, 28))

    class Gone(FakeGarmin):
        def unschedule_workout(self, sid):
            raise RuntimeError("404 Client Error: Not Found")

        def delete_workout(self, wid):
            raise RuntimeError("404 Client Error: Not Found")

    assert rs.delete_session(db, Gone(), date(2026, 10, 28)) is True


def test_garmin_failure_keeps_the_session(db):
    rs.save_sessions(db, WEEK, TODAY)
    rs.send_session(db, FakeGarmin(), date(2026, 10, 28))

    class Down(FakeGarmin):
        def unschedule_workout(self, sid):
            raise RuntimeError("503 Service Unavailable")

    with pytest.raises(RuntimeError):
        rs.delete_session(db, Down(), date(2026, 10, 28))
    assert db.query(PlannedRun).filter_by(run_date=date(2026, 10, 28)).first() is not None


# ------------------------------------------------------------------ edit / move
def test_session_text_round_trip():
    from backend.running.workout_text import session_text
    for s in parse_week(WEEK, TODAY):
        d = session_to_dict(s)
        again = session_to_dict(parse_week(session_text(d), TODAY)[0])
        assert again["steps"] == d["steps"] and again["date"] == d["date"] and again["title"] == d["title"]


def test_edit_distance_resends_and_move_reschedules(db):
    g = FakeGarmin()
    g.unscheduled = []
    rs.save_sessions(db, WEEK, TODAY)
    rs.send_session(db, g, date(2026, 10, 29))
    text = rs.session_edit_text(db, date(2026, 10, 29))
    assert "Correr 40 min" in text
    row = rs.update_session(db, g, date(2026, 10, 29), text.replace("40 min", "25 min"), TODAY)
    assert json.loads(row.workout_json)["steps"][0]["value"] == 25 * 60
    assert len(g.updated) == 1 and row.sent_at is not None  # it was on the watch -> updated there
    moved = rs.move_session(db, g, date(2026, 10, 29), date(2026, 10, 30), TODAY)
    assert moved.run_date == date(2026, 10, 30) and g.unscheduled and g.scheduled[-1][1] == "2026-10-30"
    with pytest.raises(ValueError):  # Sunday 2/11 already has a run
        rs.move_session(db, g, date(2026, 10, 30), date(2026, 11, 2), TODAY)
    with pytest.raises(ValueError):
        rs.update_session(db, g, date(2026, 10, 30), WEEK, TODAY)  # more than one session
