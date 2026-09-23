"""
Sync all Garmin Connect activities from 2026-03-23 to today (2026-09-22)
========================================================================
- Uses cached tokens (backend/.tokens/garmin_tokens.json)
- Avoids duplicates using garmin_activity_id
- Downloads running splits and strength exerciseSets
- Updates database cleanly
"""

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from garminconnect import Garmin
from backend.database.session import SessionLocal, init_db, engine
from backend.database.models import (
    Base, Activity, RunningActivity, RunningSplit,
    StrengthWorkout, StrengthExercise, ExerciseSet, Exercise, ExerciseMetadata, SyncLog
)
from backend.activities.parser import (
    parse_activity_summary, parse_running_activity, parse_strength_workout
)

load_dotenv()


def main():
    token_path = Path("./backend/.tokens/garmin_tokens.json")
    if not token_path.exists():
        print("ERROR: Tokens file not found.")
        return

    print("Conectando con Garmin Connect utilizando tokens de sesión...")
    g = Garmin()
    g.login(str(token_path))
    print("¡Conectado exitosamente!")

    # Fetch up to 200 activities
    print("Consultando todas las actividades recientes...")
    all_activities = g.get_activities(0, 200)
    print(f"Total actividades recibidas de Garmin: {len(all_activities)}")

    start_date = datetime(2026, 3, 23, 0, 0, 0)
    db = SessionLocal()

    new_count = 0
    skipped_count = 0

    for raw_act in reversed(all_activities):  # process oldest to newest
        st_str = raw_act.get("startTimeLocal") or raw_act.get("startTimeGMT")
        if not st_str:
            continue
        try:
            if "T" in st_str:
                dt = datetime.fromisoformat(st_str.replace("Z", "+00:00")).replace(tzinfo=None)
            else:
                dt = datetime.strptime(st_str[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue

        if dt < start_date:
            continue

        garmin_id = int(raw_act["activityId"])

        # Check existing
        existing = db.query(Activity).filter(Activity.garmin_activity_id == garmin_id).first()
        if existing:
            skipped_count += 1
            continue

        act_summary = parse_activity_summary(raw_act)
        act_entity = Activity(**act_summary)
        db.add(act_entity)
        db.flush()

        act_type = act_entity.activity_type
        print(f"-> Sincronizando [{dt.strftime('%Y-%m-%d %H:%M')}] {act_type}: {act_entity.activity_name} (ID: {garmin_id})")

        if act_type == "RUNNING":
            try:
                splits = g.get_activity_splits(str(garmin_id))
            except Exception as e:
                print(f"   [Aviso splits {garmin_id}]: {e}")
                splits = None

            run_obj = parse_running_activity(act_entity, raw_act, splits)
            db.add(run_obj)

        elif act_type == "STRENGTH_TRAINING":
            try:
                raw_sets = g.get_activity_exercise_sets(garmin_id)
            except Exception as e:
                print(f"   [Aviso exerciseSets {garmin_id}]: {e}")
                raw_sets = {}

            strength_obj = parse_strength_workout(db, act_entity, raw_sets)
            db.add(strength_obj)

        new_count += 1
        db.commit()

    total_in_db = db.query(Activity).count()
    print(f"\n¡Sincronización completada!")
    print(f"Nuevas actividades añadidas: {new_count}")
    print(f"Actividades ya existentes omitidas: {skipped_count}")
    print(f"Total actividades almacenadas en BD: {total_in_db}")

    db.close()


if __name__ == "__main__":
    main()

