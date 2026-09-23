"""
FastAPI Main Application Entrypoint
===================================
Antigravity Garmin Training Analytics Backend.
"""

import logging
import os
from contextlib import asynccontextmanager
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.router import router
from .database.models import Activity
from .database.session import SessionLocal, init_db
from .garmin.service import garmin_service

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("main")


import asyncio
from datetime import datetime

async def daily_sync_scheduler():
    """Checks every minute and triggers synchronization automatically daily at 19:00 (7 PM)."""
    last_synced_day = None
    logger.info("Scheduler de sincronización automática diaria (7:00 PM) activo.")
    while True:
        try:
            now = datetime.now()
            # If 19:00 and not synced yet today
            if now.hour == 19 and last_synced_day != now.date():
                logger.info("⏰ 7:00 PM detectadas: Ejecutando sincronización automática con Garmin Connect...")
                db = SessionLocal()
                try:
                    garmin_service.sync_activities(
                        db,
                        start_date_str=os.getenv("DEFAULT_START_DATE", "2026-03-23")
                    )
                    last_synced_day = now.date()
                    logger.info("✅ Sincronización automática de las 7:00 PM completada con éxito.")
                except Exception as e:
                    logger.error(f"❌ Error en la sincronización automática de las 7:00 PM: {e}")
                finally:
                    db.close()
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("Scheduler de sincronización detenido.")
            break
        except Exception as e:
            logger.error(f"Error en scheduler: {e}")
            await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: Initialize Database
    try:
        logger.info("Iniciando base de datos y creando tablas si no existen...")
        init_db()
    except Exception as e:
        logger.error(f"Error inicializando base de datos en startup: {e}")

    # If database has 0 activities, perform initial sync automatically
    try:
        db = SessionLocal()
        try:
            activity_count = db.query(Activity).count()
            if activity_count == 0:
                logger.info("Base de datos inicial vacía. Ejecutando sincronización inicial histórica...")
                try:
                    garmin_service.sync_activities(db)
                    logger.info("Sincronización inicial histórica completada exitosamente.")
                except Exception as e:
                    logger.error(f"Error en sincronización inicial automática: {e}")
        finally:
            db.close()
    except Exception as e:
        logger.error(f"Error comprobando conteo de actividades en startup: {e}")

    # Start daily 7 PM background scheduler (active in persistent containers, skipped in serverless)
    is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
    scheduler_task = None
    if not is_serverless:
        scheduler_task = asyncio.create_task(daily_sync_scheduler())

    yield

    if scheduler_task:
        scheduler_task.cancel()
    logger.info("Apagando servidor...")


app = FastAPI(
    title="Garmin Training Analytics API",
    description="Backend para análisis y visualización de entrenamientos de Garmin Connect (Running y Gimnasio)",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration
origins = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3001",
]
frontend_url = os.getenv("FRONTEND_URL")
if frontend_url:
    for u in frontend_url.split(","):
        clean_u = u.strip()
        if clean_u and clean_u not in origins:
            origins.append(clean_u)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


from fastapi.staticfiles import StaticFiles
pictures_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pictures")
if not os.path.exists(pictures_dir):
    try:
        os.makedirs(pictures_dir, exist_ok=True)
    except OSError:
        pass
if os.path.exists(pictures_dir):
    app.mount("/pictures", StaticFiles(directory=pictures_dir), name="pictures")

app.include_router(router, prefix="/api")
app.include_router(router, prefix="")


from fastapi import Request

@app.middleware("http")
async def vercel_path_middleware(request: Request, call_next):
    # Recover original requested path if Vercel rewrote it to /api/index.py
    for h in ("x-forwarded-uri", "x-matched-path", "x-now-route-matches"):
        val = request.headers.get(h)
        if val:
            clean = val.split("?")[0].strip()
            if clean and clean not in ("/api/index.py", "/api/index"):
                request.scope["path"] = clean
                break
    return await call_next(request)


@app.get("/")
@app.get("/api")
@app.get("/api/index.py")
@app.get("/index.py")
def root():
    return {
        "status": "ok",
        "service": "garmin-training-analytics",
        "docs": "/docs",
        "health": "/health",
        "calendar_week": "/api/calendar/week",
        "calendar_month": "/api/calendar/month",
        "exercises": "/api/exercises",
    }


@app.get("/health")
@app.get("/api/health")
def health_check():
    return {"status": "ok", "service": "garmin-training-analytics"}


@app.api_route("/{catchall:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def catch_all(request: Request, catchall: str):
    return {
        "status": "catchall_reached",
        "requested_path": request.url.path,
        "catchall": catchall,
        "headers": dict(request.headers),
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("BACKEND_PORT", 8000))
    host = os.getenv("BACKEND_HOST", "0.0.0.0")
    uvicorn.run("backend.main:app", host=host, port=port, reload=True)

