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
