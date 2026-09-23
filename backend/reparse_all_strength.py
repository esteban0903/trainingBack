"""
Reparse All Strength Activities
================================
Applies user's custom exercise rules and biserie/superset grouping
across all existing strength activities in the database.
"""

import logging
import sys
from backend.database.session import SessionLocal
from backend.database.models import Activity, StrengthWorkout, StrengthExercise, ExerciseSet, Exercise, ExerciseMetadata
from backend.activities.parser import parse_strength_workout
from backend.garmin.service import garmin_service

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("reparse")

def run():
    db = SessionLocal()
    client = garmin_service._get_client()

    if not client:
        logger.error("Could not initialize Garmin client.")
        return

    strength_acts = db.query(Activity).filter(Activity.activity_type == "STRENGTH_TRAINING").order_by(Activity.start_time_local.asc()).all()
    total = len(strength_acts)
    logger.info(f"Starting re-parse for {total} strength activities...")

    updated_count = 0
    for idx, act in enumerate(strength_acts, start=1):
        try:
            raw_sets = client.get_activity_exercise_sets(act.garmin_activity_id)
            if not raw_sets:
                logger.warning(f"[{idx}/{total}] No exercise sets returned for {act.id} ({act.garmin_activity_id})")
                continue

            # Delete old strength workout and cascade children
            old_workout = db.query(StrengthWorkout).filter(StrengthWorkout.activity_id == act.id).first()
            if old_workout:
                db.delete(old_workout)
                db.flush()

            # Parse new workout with updated rules and biserie merging
            new_workout = parse_strength_workout(db, act, raw_sets)
            db.add(new_workout)
            db.commit()
            updated_count += 1
            if idx % 10 == 0 or idx == total:
                logger.info(f"[{idx}/{total}] Reparsed {act.activity_name} ({act.start_time_local.strftime('%Y-%m-%d')}) -> {new_workout.exercise_count} exercises, {new_workout.total_sets_count} sets")
        except Exception as e:
            db.rollback()
            logger.error(f"[{idx}/{total}] Failed to re-parse act {act.id}: {e}")

    logger.info(f"Successfully re-parsed {updated_count}/{total} strength activities.")

    # Clean up empty exercises that have 0 session instances
    all_exs = db.query(Exercise).all()
    cleaned = 0
    for ex in all_exs:
        count = db.query(StrengthExercise).filter(StrengthExercise.exercise_id == ex.id).count()
        if count == 0:
            db.delete(ex)
            cleaned += 1
    db.commit()
    logger.info(f"Cleaned up {cleaned} unused exercises from catalog.")

    # Print summary of remaining exercises
    remaining = db.query(Exercise).all()
    print("\n=== UPDATED EXERCISE CATALOG ===")
    for e in sorted(remaining, key=lambda x: x.display_name):
        meta = db.query(ExerciseMetadata).filter(ExerciseMetadata.exercise_id == e.id).first()
        count = db.query(StrengthExercise).filter(StrengthExercise.exercise_id == e.id).count()
        mg = meta.muscle_group if meta else "None"
        print(f"ID: {e.id:2d} | Display: {e.display_name:<32} | Group: {mg:<10} | Workouts: {count}")

if __name__ == "__main__":
    run()

