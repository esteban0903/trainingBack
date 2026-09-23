"""
Script to authenticate with Garmin Connect using .env, fetch real activities,
inspect running and strength training data, and populate the database.
"""

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

load_dotenv()


def main():
    email = os.getenv("GARMIN_EMAIL")
    password = os.getenv("GARMIN_PASSWORD")
    token_dir = Path("./backend/.tokens")
    token_dir.mkdir(parents=True, exist_ok=True)
    tokenstore_path = token_dir / "garmin_tokens.json"

    print("Iniciando conexión con Garmin Connect...")
    client = Garmin(email=email, password=password)

    # 1. Login
    try:
        if tokenstore_path.exists():
            print(f"Probando tokens de sesión existentes en {tokenstore_path}...")
            try:
                client.login(str(tokenstore_path))
                print("¡Autenticación con tokens exitosa!")
            except Exception as e:
                print(f"Tokens existentes no válidos ({e}). Intentando login con credenciales...")
                client.login(str(tokenstore_path))
                print("¡Login con credenciales exitoso!")
        else:
            print("Iniciando sesión con credenciales de .env...")
            client.login(str(tokenstore_path))
            print("¡Login con credenciales exitoso! Tokens guardados en", tokenstore_path)
    except GarminConnectAuthenticationError as e:
        print(f"ERROR_AUTH: Credenciales incorrectas o problema de autenticación: {e}")
        return
    except GarminConnectTooManyRequestsError as e:
        print(f"ERROR_RATE_LIMIT: Rate limit / Cloudflare detectado: {e}")
        return
    except Exception as e:
        print(f"ERROR_LOGIN: {type(e).__name__}: {e}")
        return

    # 2. Fetch user's recent activities
    print("\nConsultando actividades de la cuenta...")
    try:
        activities = client.get_activities(0, 50)
        print(f"Se obtuvieron {len(activities)} actividades recientes.")
    except Exception as e:
        print(f"Error al consultar actividades: {e}")
        return

    if not activities:
        print("No se encontraron actividades en la cuenta.")
        return

    # Save summary sample
    samples_dir = Path("./backend/samples")
    samples_dir.mkdir(parents=True, exist_ok=True)
    with open(samples_dir / "real_activities_summary.json", "w", encoding="utf-8") as f:
        json.dump(activities, f, indent=2, ensure_ascii=False)

    print("\n--- RESUMEN DE ACTIVIDADES REALES ENCONTRADAS ---")
    running_activities = []
    strength_activities = []
    other_activities = []

    for act in activities:
        act_id = act.get("activityId")
        name = act.get("activityName")
        type_obj = act.get("activityType", {})
        type_key = (type_obj.get("typeKey", "") if isinstance(type_obj, dict) else str(type_obj)).lower()
        start_time = act.get("startTimeLocal") or act.get("startTimeGMT")
        duration = act.get("duration", 0)

        info = {
            "id": act_id,
            "name": name,
            "type_key": type_key,
            "date": start_time,
            "duration_min": round(duration / 60, 1),
            "raw": act
        }

        if "running" in type_key:
            running_activities.append(info)
        elif "strength" in type_key:
            strength_activities.append(info)
        else:
            other_activities.append(info)

    print(f"Total analizadas: {len(activities)}")
    print(f"🏃 Running: {len(running_activities)}")
    print(f"🏋️ Fuerza (Strength): {len(strength_activities)}")
    print(f"🚴 Otros / Deportes: {len(other_activities)}")

    # Print first 10 activities details
    print("\nÚltimas actividades registradas:")
    for a in activities[:10]:
        tkey = a.get("activityType", {}).get("typeKey", "unknown")
        print(f"  • [{a.get('startTimeLocal')}] ID: {a.get('activityId')} | {tkey.upper()} | '{a.get('activityName')}' | {round(a.get('duration', 0)/60, 1)} min")

    # Download detailed sample for 1 running and 1 strength
    if running_activities:
        first_run = running_activities[0]
        print(f"\nDescargando detalles y splits reales de Running (ID {first_run['id']})...")
        try:
            splits = client.get_activity_splits(str(first_run['id']))
            with open(samples_dir / "real_running_splits.json", "w", encoding="utf-8") as f:
                json.dump(splits, f, indent=2, ensure_ascii=False)
            print("  [OK] Guardado en backend/samples/real_running_splits.json")
        except Exception as e:
            print(f"  [AVISO] No se pudieron obtener splits: {e}")

    if strength_activities:
        first_strength = strength_activities[0]
        print(f"\nDescargando exerciseSets reales de Fuerza (ID {first_strength['id']})...")
        try:
            sets = client.get_activity_exercise_sets(first_strength['id'])
            with open(samples_dir / "real_strength_exercise_sets.json", "w", encoding="utf-8") as f:
                json.dump(sets, f, indent=2, ensure_ascii=False)
            print("  [OK] Guardado en backend/samples/real_strength_exercise_sets.json")
        except Exception as e:
            print(f"  [AVISO] No se pudieron obtener exerciseSets: {e}")


if __name__ == "__main__":
    main()

