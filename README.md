# Garmin Training Analytics - Backend API

High-performance FastAPI backend for synchronizing, analyzing, and serving Garmin Connect training data (running activities and gym/strength workouts) with PostgreSQL (Neon DB).

## 🚀 Features

- **Automated Daily Sync**: Built-in background scheduler that synchronizes new Garmin activities automatically every day at 7:00 PM.
- **Garmin Connect Integration**: Connects via `garminconnect` with session token persistence.
- **Dual Calendar Analytics**:
  - Weekly Monday-to-Sunday aggregation with workouts, runs, volume (lbs), and gym days.
  - Monthly Monday-to-Sunday calendar grid with daily activity chips and running distance summaries.
- **Strength Training Engine**:
  - Advanced parser for Garmin strength workouts (weights converted to lbs, rests in minutes, unilateral leg press detection, superset linking).
  - Rule-based exercise normalization (e.g., Pec Deck, Reverse Pec Deck, Seated Calf Extension, Face Pull).
  - 1RM estimations (Epley formula), PR detection, and comparison against last valid sessions.
- **Running Analytics**: Distance (km), split pace, elevation gain, heart rate curves, and cadence.
- **Database**: PostgreSQL support via Neon DB with SQLAlchemy ORM.
- **Static Asset Serving**: Serves 33+ illustrated exercise pictures via `/pictures`.

## 🆕 Latest additions

- **Warm-up detection**: Garmin only reports sets as ACTIVE/REST (warm-ups arrive as normal sets), so ramp-up sets
  (e.g. 40 → 60 → 90 → 130 lb) are flagged as warm-ups and excluded from volume, top weight, reps, progression and
  suggestions. Any set can be toggled manually (`PATCH /api/sets/{id}`); manual choices are never overwritten.
- **Clean workout names**: raw Garmin names ("Pecho + triceps", "Bogotá, D.C. - 6x400") become "Chest & Triceps",
  "Intervals 6×400"... The raw name is kept in `activities.original_name`; the split (chest, legs, back, glutes,
  shoulders) is stored in `activities.workout_split`.
- **Today's plan** (`GET /api/plan/today?date=YYYY-MM-DD&split=chest`): next split in the rotation
  (chest -> legs -> back -> glutes -> shoulders). It advances one step per weekday from the last split you trained:
  skip Monday's chest and Tuesday suggests legs; train any split and the rotation continues from it.
  It also returns the last session's sets per exercise and a double-progression target for this week.
- **Manual sessions** (`/api/manual-sessions`): therapy / strengthening / mobility with notes and an optional photo,
  shown in the calendar.
- **Automatic migrations**: new columns/tables are created on startup (`backend/database/migrations.py`), no manual SQL.
  `POST /api/maintenance/rebuild-history` re-applies naming + warm-up detection to all history.

- **Exercise animations (automatic)**: two free catalogs, no API keys: ExerciseDB V1 (~1500 exercises with GIFs)
  and free-exercise-db (~870 with start/end photos, used when ExerciseDB has nothing close).
  - The catalogs are copied once into `media_catalog` (resumable, a few requests per call; ExerciseDB rate-limits hard).
  - Each exercise is matched locally (hand-checked pins in `backend/media/matching.py`, then a scorer that checks
    movement words, equipment and variants), and its demo is downloaded **once** into `exercise_media`
    (photo pairs become a small animated SVG). Served by `GET /api/exercises/{id}/media`, cached forever.
  - New exercises are filled after every sync; `POST /api/media/fill` does the rest (call while `more` is true);
    `GET /api/media/status` shows what matched. A wrong match can be replaced from the exercise page (locked).

## ⚙️ Environment Variables

Configure the following variables in your hosting provider (Render, Railway, Fly.io, etc.):

| Variable | Description | Example |
| :--- | :--- | :--- |
| `DATABASE_URL` | PostgreSQL connection string (Neon DB) | `postgresql://user:pass@ep-...neon.tech/neondb?sslmode=require` |
| `GARMIN_EMAIL` | Garmin Connect account email | `youremail@example.com` |
| `GARMIN_PASSWORD` | Garmin Connect account password | `your_secret_password` |
| `DEFAULT_START_DATE` | Date from which activities are fetched | `2025-07-07` |
| `BACKEND_PORT` | Port the backend binds to (or `$PORT` in cloud) | `8000` |
| `BACKEND_HOST` | Host binding interface | `0.0.0.0` |
| `CRON_SECRET` | (Optional, recommended) Protects `GET /api/sync/cron` and maintenance endpoints. Vercel Cron sends it automatically | `long-random-string` |
| `MOCK_GARMIN` | Only for local testing: use fake data. Without credentials the sync now fails instead of writing mock data | `false` |

## 🛠️ Local Development & Deployment

### Local Setup
```bash
# Create virtual environment
python -m venv .venv
source .venv/bin/activate # On Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Run server
python main.py
# Or with uvicorn:
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### Production Deployment (Render / Railway / Docker)

- **Build Command**: `pip install -r requirements.txt`
- **Start Command**: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Procfile** and **Dockerfile** are included out-of-the-box.

## Android app (APK)

The app is a thin Android shell (Capacitor) around the deployed front, so every Vercel deploy updates it without rebuilding the APK.

```
cd frontend
build-apk.bat        # needs Node 20+, JDK 21 (Android Studio's) and the Android SDK
```

Output: `frontend/dist/training.apk` (debug build: copy it to the phone and install). On the phone, link it as owner in Settings > Owner access (paste the key). It can also be installed straight from Chrome with "Add to Home screen" (PWA manifest included).
