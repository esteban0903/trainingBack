"""
Migration and Historical Sync to Neon PostgreSQL
================================================
1. Copies all existing 135 parsed activities (March 23, 2026 to present) from SQLite to Neon DB.
2. Merges INCLINE_DUMBBELL_FLYE into REVERSE_PEC_DECK (Back).
3. Translates all muscle groups to clean English (Chest, Back, Legs, Biceps, Triceps, Shoulders, Abs, Other).
4. Links all 33 exercise pictures.
5. Fetches and imports ONLY the missing historical activities (2025-07-07 to 2026-03-22) from Garmin Connect.
"""

import os
import sqlite3
import urllib.parse
from datetime import datetime
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

load_dotenv()

SQLITE_PATH = "backend/garmin_data.db"
NEON_URL = os.getenv("DATABASE_URL")

SPANISH_TO_ENGLISH_MG = {
    "Pecho": "Chest",
    "Espalda": "Back",
    "Pierna": "Legs",
    "Bíceps": "Biceps",
    "Tríceps": "Triceps",
    "Hombro": "Shoulders",
    "Abdomen": "Abs",
    "Otros": "Other",
}

def migrate_sqlite_data():
    print(f"Connecting to SQLite: {SQLITE_PATH}")
    sq_conn = sqlite3.connect(SQLITE_PATH)
    sq_conn.row_factory = sqlite3.Row
    sq_c = sq_conn.cursor()

    print(f"Connecting to Neon Postgres: {NEON_URL.split('@')[-1]}")
    pg_engine = create_engine(NEON_URL)
    
    with pg_engine.begin() as pg_conn:
        # Clear any existing rows to ensure clean migration
        for t in ["exercise_sets", "strength_exercises", "strength_workouts", "running_splits", "running_activities", "activities", "exercise_metadata", "exercises", "sync_logs"]:
            pg_conn.execute(text(f"TRUNCATE TABLE {t} CASCADE;"))
        print("Truncated Neon tables.")

        # 1. Exercises (Skip ID 19 INCLINE_DUMBBELL_FLYE, we merge it into 43 REVERSE_PEC_DECK)
        sq_exs = sq_c.execute("SELECT * FROM exercises").fetchall()
        for ex in sq_exs:
            if ex["name"] == "INCLINE_DUMBBELL_FLYE":
                continue
            cat = SPANISH_TO_ENGLISH_MG.get(ex["default_category"], ex["default_category"])
            pg_conn.execute(
                text("INSERT INTO exercises (id, name, display_name, default_category, image_url) VALUES (:id, :name, :display_name, :default_category, :image_url)"),
                {
                    "id": ex["id"],
                    "name": ex["name"],
                    "display_name": ex["display_name"],
                    "default_category": cat,
                    "image_url": ex["image_url"],
                }
            )
        print(f"Migrated {len(sq_exs)} exercises.")

        # 2. Exercise Metadata
        sq_meta = sq_c.execute("SELECT * FROM exercise_metadata").fetchall()
        for meta in sq_meta:
            if meta["exercise_id"] == 19:
                continue
            mg = SPANISH_TO_ENGLISH_MG.get(meta["muscle_group"], meta["muscle_group"])
            pg_conn.execute(
                text("INSERT INTO exercise_metadata (id, exercise_id, muscle_group, image_url, notes) VALUES (:id, :exercise_id, :muscle_group, :image_url, :notes)"),
                {
                    "id": meta["id"],
                    "exercise_id": meta["exercise_id"],
                    "muscle_group": mg,
                    "image_url": meta["image_url"],
                    "notes": meta["notes"],
                }
            )
        print(f"Migrated {len(sq_meta)} exercise metadata.")

        # 3. Activities
        sq_acts = sq_c.execute("SELECT * FROM activities").fetchall()
        for act in sq_acts:
            pg_conn.execute(
                text("""
                    INSERT INTO activities (
                        id, garmin_activity_id, activity_name, activity_type, raw_type_key,
                        start_time_local, start_time_gmt, duration_seconds, elapsed_duration_seconds,
                        moving_duration_seconds, calories, average_hr, max_hr, created_at, updated_at
                    ) VALUES (
                        :id, :garmin_activity_id, :activity_name, :activity_type, :raw_type_key,
                        :start_time_local, :start_time_gmt, :duration_seconds, :elapsed_duration_seconds,
                        :moving_duration_seconds, :calories, :average_hr, :max_hr, :created_at, :updated_at
                    )
                """),
                dict(act)
            )
        print(f"Migrated {len(sq_acts)} activities.")

        # 4. Running Activities
        sq_run = sq_c.execute("SELECT * FROM running_activities").fetchall()
        for r in sq_run:
            pg_conn.execute(
                text("""
                    INSERT INTO running_activities (
                        id, activity_id, distance_meters, average_speed_mps, max_speed_mps,
                        average_pace_sec_km, elevation_gain, elevation_loss, avg_cadence, avg_stride_length
                    ) VALUES (
                        :id, :activity_id, :distance_meters, :average_speed_mps, :max_speed_mps,
                        :average_pace_sec_km, :elevation_gain, :elevation_loss, :avg_cadence, :avg_stride_length
                    )
                """),
                dict(r)
            )
        print(f"Migrated {len(sq_run)} running activities.")

        # 5. Running Splits
        sq_splits = sq_c.execute("SELECT * FROM running_splits").fetchall()
        for s in sq_splits:
            pg_conn.execute(
                text("""
                    INSERT INTO running_splits (
                        id, running_activity_id, lap_index, distance_meters, duration_seconds,
                        pace_sec_km, average_hr, max_hr, calories, elevation_gain, elevation_loss
                    ) VALUES (
                        :id, :running_activity_id, :lap_index, :distance_meters, :duration_seconds,
                        :pace_sec_km, :average_hr, :max_hr, :calories, :elevation_gain, :elevation_loss
                    )
                """),
                dict(s)
            )
        print(f"Migrated {len(sq_splits)} running splits.")

        # 6. Strength Workouts
        sq_work = sq_c.execute("SELECT * FROM strength_workouts").fetchall()
        for w in sq_work:
            pg_conn.execute(
                text("""
                    INSERT INTO strength_workouts (
                        id, activity_id, total_volume_kg, total_sets_count, exercise_count,
                        active_duration_seconds, rest_duration_seconds
                    ) VALUES (
                        :id, :activity_id, :total_volume_kg, :total_sets_count, :exercise_count,
                        :active_duration_seconds, :rest_duration_seconds
                    )
                """),
                dict(w)
            )
        print(f"Migrated {len(sq_work)} strength workouts.")

        # 7. Strength Exercises (Remap exercise_id 19 -> 43)
        sq_se = sq_c.execute("SELECT * FROM strength_exercises").fetchall()
        remapped_flyes = 0
        for se in sq_se:
            d = dict(se)
            if d["exercise_id"] == 19:
                d["exercise_id"] = 43
                remapped_flyes += 1
            pg_conn.execute(
                text("""
                    INSERT INTO strength_exercises (
                        id, workout_id, exercise_id, order_in_workout, total_volume_kg,
                        best_weight_kg, max_reps, total_active_sets
                    ) VALUES (
                        :id, :workout_id, :exercise_id, :order_in_workout, :total_volume_kg,
                        :best_weight_kg, :max_reps, :total_active_sets
                    )
                """),
                d
            )
        print(f"Migrated {len(sq_se)} strength exercises (remapped {remapped_flyes} Incline Flyes to Reverse Pec Deck).")

        # 8. Exercise Sets
        sq_sets = sq_c.execute("SELECT * FROM exercise_sets").fetchall()
        for st in sq_sets:
            pg_conn.execute(
                text("""
                    INSERT INTO exercise_sets (
                        id, strength_exercise_id, set_order, set_type, reps, weight_kg,
                        duration_seconds, rest_seconds
                    ) VALUES (
                        :id, :strength_exercise_id, :set_order, :set_type, :reps, :weight_kg,
                        :duration_seconds, :rest_seconds
                    )
                """),
                dict(st)
            )
        print(f"Migrated {len(sq_sets)} exercise sets.")

        # 9. Sync Logs
        sq_logs = sq_c.execute("SELECT * FROM sync_logs").fetchall()
        for lg in sq_logs:
            pg_conn.execute(
                text("""
                    INSERT INTO sync_logs (
                        id, sync_start, sync_end, activities_fetched, activities_new, status, message
                    ) VALUES (
                        :id, :sync_start, :sync_end, :activities_fetched, :activities_new, :status, :message
                    )
                """),
                dict(lg)
            )

        # 10. Update PostgreSQL Sequences to MAX(id) + 1
        for table in ["activities", "running_activities", "running_splits", "exercises", "exercise_metadata", "strength_workouts", "strength_exercises", "exercise_sets", "sync_logs"]:
            pg_conn.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) + 1 FROM {table}), 1), false);"))
        print("PostgreSQL sequences reset successfully.")

    sq_conn.close()
    print("Migration from SQLite to Neon Postgres complete!")


def sync_historical_before_march_23():
    """
    Fetches activities from Garmin Connect between 2025-07-07 and 2026-03-22
    and imports them into Neon DB.
    """
    from backend.database.session import SessionLocal
    from backend.database.models import Activity, RunningActivity, RunningSplit, StrengthWorkout, Exercise, ExerciseMetadata
    from backend.activities.parser import parse_activity_summary, parse_running_activity, parse_strength_workout
    from backend.garmin.service import garmin_service

    print("\n--- Starting Historical Sync for activities before March 23, 2026 ---")
    client = garmin_service._get_client()
    if not client:
        print("Failed to authenticate Garmin client.")
        return

    # Fetch activities in date range: 2025-07-07 to 2026-03-22
    raw_activities = client.get_activities_by_date("2025-07-07", "2026-03-22")
    print(f"Found {len(raw_activities)} activities in Garmin between 2025-07-07 and 2026-03-22.")

    db = SessionLocal()
    imported_count = 0

    # Sort chronological (oldest to newest)
    raw_activities.sort(key=lambda x: x.get("startTimeLocal", ""))

    for idx, raw_act in enumerate(raw_activities, start=1):
        garmin_id = int(raw_act.get("activityId"))
        
        # Check if already in Neon DB
        existing = db.query(Activity).filter(Activity.garmin_activity_id == garmin_id).first()
        if existing:
            continue

        try:
            summary_data = parse_activity_summary(raw_act)
            act_entity = Activity(**summary_data)
            db.add(act_entity)
            db.flush()

            if act_entity.activity_type == "RUNNING":
                try:
                    raw_splits = client.get_activity_splits(str(garmin_id))
                except Exception as e:
                    raw_splits = None
                running_obj = parse_running_activity(act_entity, raw_act, raw_splits)
                db.add(running_obj)
            elif act_entity.activity_type == "STRENGTH_TRAINING":
                try:
                    raw_sets = client.get_activity_exercise_sets(garmin_id)
                except Exception as e:
                    raw_sets = {}
                strength_obj = parse_strength_workout(db, act_entity, raw_sets)
                db.add(strength_obj)

            db.commit()
            imported_count += 1
            if idx % 10 == 0 or idx == len(raw_activities):
                print(f"[{idx}/{len(raw_activities)}] Imported {act_entity.activity_name} ({act_entity.start_time_local.strftime('%Y-%m-%d')})")
        except Exception as e:
            db.rollback()
            print(f"Error importing {garmin_id}: {e}")

    db.close()
    print(f"Successfully imported {imported_count} historical activities into Neon DB.")


def relink_all_pictures():
    """Ensure all pictures in pictures/ are linked to exercises in Neon DB."""
    from backend.database.session import SessionLocal
    from backend.database.models import Exercise, ExerciseMetadata

    db = SessionLocal()
    pictures_dir = os.path.abspath("pictures")
    files = os.listdir(pictures_dir)

    exercises = db.query(Exercise).all()
    for ex in exercises:
        target = ex.display_name.lower().replace("-", " ").replace("_", " ").strip()
        matched = None
        for f in files:
            base, ext = os.path.splitext(f)
            if ext.lower() in [".png", ".jpg", ".jpeg", ".webp"]:
                clean_base = base.lower().replace("-", " ").replace("_", " ").strip()
                if clean_base == target:
                    matched = f"/pictures/{urllib.parse.quote(f)}"
                    break
        if matched:
            ex.image_url = matched
            meta = db.query(ExerciseMetadata).filter(ExerciseMetadata.exercise_id == ex.id).first()
            if meta:
                meta.image_url = matched
    db.commit()
    db.close()
    print("Pictures relinked successfully.")


if __name__ == "__main__":
    migrate_sqlite_data()
    sync_historical_before_march_23()
    relink_all_pictures()

