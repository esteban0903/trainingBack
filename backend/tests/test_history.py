from datetime import datetime
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.models import Activity, Base, Exercise, StrengthExercise, StrengthWorkout
from backend.analytics.progression import get_exercise_history_by_week
from backend.workouts.catalog import get_or_create_exercise


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    yield db
    db.close()


def test_exercise_history_by_week_distinguishes_not_trained(test_db):
    ex = get_or_create_exercise(test_db, "SQUAT", "SQUAT")

    # Week 1: 2026-03-23 (Monday)
    act1 = Activity(garmin_activity_id=10, activity_name="Legs 1", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 3, 23, 10, 0))
    test_db.add(act1)
    test_db.flush()
    w1 = StrengthWorkout(activity_id=act1.id, total_volume_kg=2400.0, total_sets_count=4)
    test_db.add(w1)
    test_db.flush()
    se1 = StrengthExercise(workout_id=w1.id, exercise_id=ex.id, order_in_workout=1, best_weight_kg=80.0, max_reps=8, total_active_sets=4, total_volume_kg=2400.0)
    test_db.add(se1)

    # Week 2 (2026-03-30): NOT TRAINED

    # Week 3: 2026-04-06 (Monday)
    act3 = Activity(garmin_activity_id=12, activity_name="Legs 3", activity_type="STRENGTH_TRAINING", start_time_local=datetime(2026, 4, 6, 10, 0))
    test_db.add(act3)
    test_db.flush()
    w3 = StrengthWorkout(activity_id=act3.id, total_volume_kg=2600.0, total_sets_count=4)
    test_db.add(w3)
    test_db.flush()
    se3 = StrengthExercise(workout_id=w3.id, exercise_id=ex.id, order_in_workout=1, best_weight_kg=85.0, max_reps=8, total_active_sets=4, total_volume_kg=2600.0)
    test_db.add(se3)
    test_db.commit()

    weeks = get_exercise_history_by_week(test_db, ex.id, start_date=datetime(2026, 3, 23).date(), end_date=datetime(2026, 4, 12).date())
    assert len(weeks) == 3
    assert weeks[0]["status"] == "TRAINED"
    assert weeks[0]["best_weight_kg"] == 80.0
    assert weeks[1]["status"] == "NOT_TRAINED"
    assert weeks[1]["best_weight_kg"] is None
    assert weeks[2]["status"] == "TRAINED"
    assert weeks[2]["best_weight_kg"] == 85.0

