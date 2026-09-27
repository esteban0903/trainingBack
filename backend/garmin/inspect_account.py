"""
Garmin Account Inspector CLI
=============================
Inspects Garmin Connect account data safely, authenticates using garth tokens,
extracts raw JSON payloads for Running and Strength Training, and saves them
in backend/samples/ for inspection and model verification without assumptions.
"""

import argparse
import getpass
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

# Add parent directory to path so we can import from backend
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("garmin_inspector")


def get_tokenstore_path() -> Path:
    is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
    default_dir = "/tmp/.tokens" if is_serverless else "./backend/.tokens"
    token_dir = os.getenv("GARMIN_TOKENS_DIR", default_dir)
    p = Path(token_dir).expanduser()
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    token_file = p / "garmin_tokens.json"

    # Restore tokens from environment variable if present and file does not exist
    if not token_file.exists():
        tokens_b64 = os.getenv("GARMIN_TOKENS_BASE64")
        tokens_json = os.getenv("GARMIN_TOKENS_JSON")
        if tokens_b64:
            try:
                import base64
                decoded = base64.b64decode(tokens_b64.strip()).decode("utf-8")
                token_file.write_text(decoded, encoding="utf-8")
                logger.info("Restaurados tokens de Garmin desde GARMIN_TOKENS_BASE64")
            except Exception as e:
                logger.warning(f"No se pudo cargar GARMIN_TOKENS_BASE64: {e}")
        elif tokens_json:
            try:
                token_file.write_text(tokens_json.strip(), encoding="utf-8")
                logger.info("Restaurados tokens de Garmin desde GARMIN_TOKENS_JSON")
            except Exception as e:
                logger.warning(f"No se pudo cargar GARMIN_TOKENS_JSON: {e}")

    return token_file


def get_samples_dir() -> Path:
    is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
    p = Path("/tmp/samples") if is_serverless else (Path(__file__).resolve().parent.parent / "samples")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def init_garmin_client(
    email: Optional[str] = None,
    password: Optional[str] = None,
    tokenstore_path: Optional[Path] = None,
) -> Garmin:
    if tokenstore_path is None:
        tokenstore_path = get_tokenstore_path()

    token_path_str = str(tokenstore_path)
    client = Garmin(email=email, password=password)

    # 1. Try to load from cached tokenstore
    if tokenstore_path.exists():
        logger.info(f"Intentando autenticar con tokens existentes en {token_path_str}...")
        try:
            client.login(token_path_str)
            logger.info("¡Autenticación exitosa mediante tokens guardados!")
            return client
        except Exception as e:
            logger.warning(f"Tokens guardados expirados o inválidos ({e}). Intentando re-login...")

    # 2. Try with credentials
    if not email or not password:
        is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
        if is_serverless:
            raise GarminConnectAuthenticationError(
                "Garmin credentials (GARMIN_EMAIL, GARMIN_PASSWORD or GARMIN_TOKENS_BASE64) missing in serverless environment."
            )
        logger.info("Por favor introduce tus credenciales de Garmin Connect:")
        email = input("Garmin Email: ").strip()
        password = getpass.getpass("Garmin Password: ").strip()

    client = Garmin(email=email, password=password)
    logger.info("Iniciando sesión en Garmin Connect con credenciales...")
    try:
        client.login(token_path_str)
        logger.info(f"¡Inicio de sesión exitoso! Tokens guardados en {token_path_str}")
        return client
    except GarminConnectAuthenticationError as e:
        logger.error(f"Error de autenticación Garmin: {e}")
        raise
    except GarminConnectTooManyRequestsError as e:
        logger.error(f"Límite de peticiones de Garmin alcanzado (Cloudflare / 429): {e}")
        raise
    except Exception as e:
        logger.error(f"Error al conectar con Garmin: {e}")
        raise


def inspect_and_save_samples(client: Garmin, limit: int = 50):
    samples_dir = get_samples_dir()
    logger.info(f"Descargando las últimas {limit} actividades...")

    activities = client.get_activities(0, limit)
    if not activities:
        logger.warning("No se encontraron actividades en la cuenta.")
        return

    summary_file = samples_dir / "sample_activities_summary.json"
    with open(summary_file, "w", encoding="utf-8") as f:
        json.dump(activities, f, indent=2, ensure_ascii=False)
    logger.info(f"Guardado resumen de {len(activities)} actividades en {summary_file}")

    running_found = False
    strength_found = False

    for act in activities:
        act_id = act.get("activityId")
        act_name = act.get("activityName", "Unknown")
        act_type = act.get("activityType", {}).get("typeKey", "")
        start_time = act.get("startTimeLocal", "")

        logger.info(f"-> Actividad {act_id}: '{act_name}' | Tipo: '{act_type}' | Fecha: {start_time}")

        # Check for Running
        if ("running" in act_type.lower() or act_type.lower() == "running") and not running_found:
            logger.info(f"   [RUNNING DETECTADA] Descargando detalles y splits para ID {act_id}...")
            try:
                splits = client.get_activity_splits(str(act_id))
                splits_file = samples_dir / "sample_running_splits.json"
                with open(splits_file, "w", encoding="utf-8") as f:
                    json.dump(splits, f, indent=2, ensure_ascii=False)

                act_detail = client.get_activity(str(act_id))
                detail_file = samples_dir / "sample_running_activity.json"
                with open(detail_file, "w", encoding="utf-8") as f:
                    json.dump(act_detail, f, indent=2, ensure_ascii=False)

                logger.info(f"   [OK] Guardados datos de Running en {detail_file.name} y {splits_file.name}")
                running_found = True
            except Exception as e:
                logger.error(f"   [ERROR] Error al descargar splits de running: {e}")

        # Check for Strength Training
        if ("strength" in act_type.lower() or act_type.lower() == "strength_training") and not strength_found:
            logger.info(f"   [FUERZA DETECTADA] Descargando exerciseSets para ID {act_id}...")
            try:
                exercise_sets = client.get_activity_exercise_sets(act_id)
                sets_file = samples_dir / "sample_strength_exercise_sets.json"
                with open(sets_file, "w", encoding="utf-8") as f:
                    json.dump(exercise_sets, f, indent=2, ensure_ascii=False)

                act_detail = client.get_activity(str(act_id))
                detail_file = samples_dir / "sample_strength_activity.json"
                with open(detail_file, "w", encoding="utf-8") as f:
                    json.dump(act_detail, f, indent=2, ensure_ascii=False)

                logger.info(f"   [OK] Guardados datos de Fuerza en {detail_file.name} y {sets_file.name}")
                strength_found = True
            except Exception as e:
                logger.error(f"   [ERROR] Error al descargar exerciseSets de fuerza: {e}")

        if running_found and strength_found:
            break

    logger.info("Inspección completada. Revisa la carpeta backend/samples/ para ver los JSONs reales.")


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Inspeccionar datos de Garmin Connect")
    parser.add_argument("--email", help="Email de Garmin Connect (opcional si se usa .env)")
    parser.add_argument("--password", help="Password de Garmin Connect (opcional si se usa .env)")
    parser.add_argument("--limit", type=int, default=30, help="Número de actividades a consultar")
    args = parser.parse_args()

    email = args.email or os.getenv("GARMIN_EMAIL")
    password = args.password or os.getenv("GARMIN_PASSWORD")

    try:
        client = init_garmin_client(email, password)
        inspect_and_save_samples(client, limit=args.limit)
    except Exception as e:
        logger.error(f"La inspección falló: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()

