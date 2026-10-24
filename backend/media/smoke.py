"""
Smoke test of the exercise media pipeline against the REAL APIs, on a throwaway SQLite DB
=========================================================================================
    python -m backend.media.smoke                 # uses ./media_smoke.db
    python -m backend.media.smoke --keep          # don't wipe the DB first

It never touches your real database: DATABASE_URL is forced to SQLite before
anything else is imported. Creates the exercises from /pictures plus a few new
ones, loads both catalogs, fills the media and prints what matched.
Afterwards you can run the API on the same DB to look at the result:
    $env:DATABASE_URL="sqlite:///./media_smoke.db"; uvicorn backend.main:app --port 8000
"""

import os
import sys
import time

DB_FILE = os.path.abspath("media_smoke.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB_FILE.replace(os.sep, '/')}"

if "--keep" not in sys.argv and os.path.exists(DB_FILE):
    os.remove(DB_FILE)

from backend.database.models import ExerciseMedia  # noqa: E402
from backend.database.session import SessionLocal, init_db  # noqa: E402
from backend.media import service  # noqa: E402
from backend.workouts.catalog import get_or_create_exercise  # noqa: E402

PICTURES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "pictures")
NEW_ONES = [  # not pinned: exercised by the automatic matcher
    "Cable Crossover", "Dumbbell Shrug", "Romanian Deadlift", "Lat Pulldown", "Hack Squat",
    "Arnold Press", "Preacher Curl", "Skull Crusher", "Dumbbell Bench Press", "Barbell Row",
    "Seated Cable Row", "Goblet Squat", "Hanging Leg Raise", "Push Up", "Chin Up",
]


def main() -> int:
    init_db()
    db = SessionLocal()
    names = sorted({os.path.splitext(f)[0] for f in os.listdir(PICTURES)}) if os.path.isdir(PICTURES) else []
    for n in names + NEW_ONES:
        get_or_create_exercise(db, n.upper().replace(" ", "_").replace("-", "_"), "OTHER", display_name=n)
    db.commit()
    print(f"{len(names) + len(NEW_ONES)} exercises created in {DB_FILE}")

    t0 = time.monotonic()
    for i in range(80):
        r = service.fill_missing_media(db, max_items=8, time_budget_s=8.0)
        cat = r["catalog"]
        print(
            f"[{time.monotonic() - t0:5.0f}s] catalog exercisedb={cat['exercisedb']['rows']}"
            f"{'' if cat['exercisedb']['complete'] else '…'} freedb={cat['freedb']['rows']}"
            f"{'' if cat['freedb']['complete'] else '…'} | checked {r['checked']}, found {r['found']}, "
            f"remaining {r['remaining']} {cat.get('errors', '')}"
        )
        if not r["more"]:
            break

    print()
    print(f"{'exercise':34s} {'status':10s} {'source':10s} {'score':5s}  match")
    ok = 0
    from backend.database.models import Exercise

    for ex in db.query(Exercise).order_by(Exercise.display_name).all():
        m = db.query(ExerciseMedia).filter_by(exercise_id=ex.id).first()
        if m is None:
            print(f"{ex.display_name:34s} {'-':10s}")
            continue
        ok += m.status == "OK"
        size = f"{len(m.data) // 1024}KB" if m.data else ""
        score = f"{m.match_score:.2f}" if m.match_score is not None else ""
        print(f"{ex.display_name:34s} {m.status:10s} {m.source or '':10s} {score:5s}  {m.external_name or m.message or ''} {size}")
    total = db.query(Exercise).count()
    print(f"\n{ok}/{total} exercises with media")
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
