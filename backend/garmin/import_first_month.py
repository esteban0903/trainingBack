"""
Import First Month of Real Garmin Activities (2026-03-23 to 2026-04-19)
======================================================================
1. Connects to Garmin Connect with cached session tokens.
2. Extracts real Running (with splits) and Strength (with exerciseSets).
3. Resets DB and populates it with real Garmin data.
4. Generates a comprehensive week-by-week report for the 4 weeks.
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
from backend.analytics.progression import (
    analyze_progression, get_last_valid_exercise_session, calculate_1rm
)
from backend.workouts.catalog import get_or_create_exercise

load_dotenv()


def main():
    token_path = Path("./backend/.tokens/garmin_tokens.json")
    if not token_path.exists():
        print("ERROR: Tokens file not found. Please log in first.")
        return

    print("Conectando con Garmin Connect utilizando tokens guardados...")
    g = Garmin()
    g.login(str(token_path))
    print("¡Conectado exitosamente!")

    # Fetch activities
    print("Descargando actividades de la cuenta...")
    all_activities = g.get_activities(0, 150)
    print(f"Total actividades descargadas: {len(all_activities)}")

    # Define the 4 weeks starting from 2026-03-23
    start_date = datetime(2026, 3, 23, 0, 0, 0)
    end_date = start_date + timedelta(weeks=4)  # 2026-04-20 00:00:00

    print(f"\nFiltrando el primer mes de 4 semanas:")
    print(f"Desde: {start_date.strftime('%Y-%m-%d')} (Lunes)")
    print(f"Hasta: {(end_date - timedelta(seconds=1)).strftime('%Y-%m-%d')} (Domingo)")

    # Activities in range
    month_activities = []
    for act in all_activities:
        st_str = act.get("startTimeLocal") or act.get("startTimeGMT")
        if not st_str:
            continue
        try:
            if "T" in st_str:
                dt = datetime.fromisoformat(st_str.replace("Z", "+00:00"))
                dt = dt.replace(tzinfo=None)
            else:
                dt = datetime.strptime(st_str[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue

        if start_date <= dt < end_date:
            month_activities.append((dt, act))

    # Also sort chronologically (oldest to newest)
    month_activities.sort(key=lambda x: x[0])
    print(f"Actividades encontradas en el primer mes: {len(month_activities)}")

    # Re-initialize clean DB
    print("\nInicializando base de datos para almacenar datos reales de Garmin...")
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()

    # Store samples
    samples_dir = Path("./backend/samples")
    samples_dir.mkdir(parents=True, exist_ok=True)

    report_weeks = {
        0: {"label": "Semana 1 (23 Mar - 29 Mar 2026)", "activities": []},
        1: {"label": "Semana 2 (30 Mar - 05 Abr 2026)", "activities": []},
        2: {"label": "Semana 3 (06 Abr - 12 Abr 2026)", "activities": []},
        3: {"label": "Semana 4 (13 Abr - 19 Abr 2026)", "activities": []},
    }

    running_sample_saved = False
    strength_sample_saved = False

    for dt, raw_act in month_activities:
        garmin_id = int(raw_act["activityId"])
        act_summary = parse_activity_summary(raw_act)
        act_entity = Activity(**act_summary)
        db.add(act_entity)
        db.flush()

        week_idx = (dt - start_date).days // 7
        if week_idx > 3:
            week_idx = 3

        act_type = act_entity.activity_type
        print(f"-> Procesando [{dt.strftime('%Y-%m-%d %H:%M')}] {act_type}: {act_entity.activity_name} (ID: {garmin_id})")

        act_report_item = {
            "id": act_entity.id,
            "garmin_id": garmin_id,
            "name": act_entity.activity_name,
            "type": act_type,
            "date": dt.strftime("%A %d %b %H:%M"),
            "duration_min": round(act_entity.duration_seconds / 60, 1),
            "calories": act_entity.calories,
            "hr": act_entity.average_hr,
            "details": {}
        }

        if act_type == "RUNNING":
            try:
                splits = g.get_activity_splits(str(garmin_id))
                if not running_sample_saved:
                    with open(samples_dir / "real_running_splits.json", "w", encoding="utf-8") as f:
                        json.dump(splits, f, indent=2, ensure_ascii=False)
                    running_sample_saved = True
            except Exception as e:
                print(f"   [Aviso splits]: {e}")
                splits = None

            run_obj = parse_running_activity(act_entity, raw_act, splits)
            db.add(run_obj)
            db.flush()

            dist_km = round(run_obj.distance_meters / 1000.0, 2)
            pace_sec = run_obj.average_pace_sec_km
            pace_str = f"{int(pace_sec // 60)}:{int(pace_sec % 60):02d} /km" if pace_sec > 0 else "N/A"

            act_report_item["details"] = {
                "distance_km": dist_km,
                "pace": pace_str,
                "splits_count": len(run_obj.splits),
                "splits": [
                    {"km": s.lap_index, "pace": f"{int(s.pace_sec_km//60)}:{int(s.pace_sec_km%60):02d} /km", "hr": s.average_hr}
                    for s in run_obj.splits[:5]
                ]
            }

        elif act_type == "STRENGTH_TRAINING":
            try:
                raw_sets = g.get_activity_exercise_sets(garmin_id)
                if not strength_sample_saved:
                    with open(samples_dir / "real_strength_exercise_sets.json", "w", encoding="utf-8") as f:
                        json.dump(raw_sets, f, indent=2, ensure_ascii=False)
                    strength_sample_saved = True
            except Exception as e:
                print(f"   [Aviso exerciseSets]: {e}")
                raw_sets = {}

            strength_obj = parse_strength_workout(db, act_entity, raw_sets)
            db.add(strength_obj)
            db.flush()

            exercises_summary = []
            for se in strength_obj.exercises:
                # Comparison with last valid session
                prev = get_last_valid_exercise_session(db, se.exercise_id, act_entity.start_time_local, exclude_exercise_instance_id=se.id)
                prog = analyze_progression(se, prev)
                exercises_summary.append({
                    "name": se.exercise.display_name,
                    "muscle_group": se.exercise.metadata_info.muscle_group if se.exercise.metadata_info else "Otros",
                    "weight_kg": se.best_weight_kg,
                    "reps": se.max_reps,
                    "sets": se.total_active_sets,
                    "volume_kg": se.total_volume_kg,
                    "progression": prog["badge_text"]
                })

            act_report_item["details"] = {
                "total_volume_kg": strength_obj.total_volume_kg,
                "total_sets": strength_obj.total_sets_count,
                "exercises_count": len(strength_obj.exercises),
                "exercises": exercises_summary
            }

        report_weeks[week_idx]["activities"].append(act_report_item)

    # Log sync
    sync_log = SyncLog(
        sync_start=datetime.utcnow(),
        sync_end=datetime.utcnow(),
        activities_fetched=len(all_activities),
        activities_new=len(month_activities),
        status="SUCCESS",
        message=f"Primer mes real sincronizado ({len(month_activities)} actividades)."
    )
    db.add(sync_log)
    db.commit()
    db.close()

    # Save month report
    with open(samples_dir / "first_month_report.json", "w", encoding="utf-8") as f:
        json.dump(report_weeks, f, indent=2, ensure_ascii=False)

    print("\n¡Sincronización del primer mes finalizada e indexada en la base de datos!")


if __name__ == "__main__":
    main()

