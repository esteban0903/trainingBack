"""
Lightweight, idempotent migrations
==================================
The project has no Alembic, and on Vercel the ASGI lifespan is not guaranteed
to run, so `ensure_schema()` is called once per process at import time
(see backend/main.py). It:

1. creates missing tables (create_all is a no-op for existing ones),
2. adds new columns to existing tables (SQLite + PostgreSQL safe),
3. runs versioned data migrations exactly once (tracked in app_meta).
"""

import logging
from typing import Dict, List, Tuple

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, selectinload

from .models import (
    Activity,
    AppMeta,
    Base,
    Exercise,
    ExerciseMetadata,
    PlannedRun,
    StrengthExercise,
    StrengthWorkout,
)

logger = logging.getLogger("migrations")

# table -> [(column, DDL type)]
NEW_COLUMNS: Dict[str, List[Tuple[str, str]]] = {
    "activities": [
        ("original_name", "VARCHAR(255)"),
        ("workout_split", "VARCHAR(30)"),
        ("aerobic_te", "FLOAT"),
        ("anaerobic_te", "FLOAT"),
        ("training_load", "FLOAT"),
        ("metrics_json", "TEXT"),
    ],
    "exercise_sets": [
        ("set_type_source", "VARCHAR(10)"),
    ],
    "planned_runs": [
        ("title", "VARCHAR(60)"),
        ("workout_json", "TEXT"),
        ("garmin_workout_id", "BIGINT"),
        ("garmin_schedule_id", "BIGINT"),
        ("sent_at", "TIMESTAMP"),
        ("send_error", "TEXT"),
    ],
    "manual_sessions": [
        ("photo_id", "INTEGER"),
    ],
    "daily_wellness": [
        ("resting_hr_7d", "INTEGER"),
        ("body_battery_wake", "INTEGER"),
        ("body_battery_high", "INTEGER"),
        ("stress_avg", "INTEGER"),
        ("acwr_percent", "INTEGER"),
        ("acwr_feedback", "VARCHAR(30)"),
    ],
}

DATA_VERSION = 3

MUSCLE_GROUP_MAP = {
    "pecho": "Chest",
    "espalda": "Back",
    "pierna": "Legs",
    "piernas": "Legs",
    "bíceps": "Biceps",
    "biceps": "Biceps",
    "tríceps": "Triceps",
    "triceps": "Triceps",
    "hombro": "Shoulders",
    "hombros": "Shoulders",
    "abdomen": "Abs",
    "otros": "Other",
}


def _add_missing_columns(engine: Engine) -> None:
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    for table, cols in NEW_COLUMNS.items():
        if table not in existing_tables:
            continue
        present = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in cols:
            if name in present:
                continue
            logger.info(f"Adding column {table}.{name}")
            # IF NOT EXISTS (PostgreSQL) keeps two cold starts racing each other safe.
            guard = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {guard}{name} {ddl}"))


def _get_meta(db: Session, key: str) -> str:
    row = db.get(AppMeta, key)
    return row.value if row and row.value is not None else ""


def _set_meta(db: Session, key: str, value: str) -> None:
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=value))
    else:
        row.value = value


def _eager_workouts(db: Session):
    return db.query(StrengthWorkout).options(
        selectinload(StrengthWorkout.exercises).selectinload(StrengthExercise.sets),
        selectinload(StrengthWorkout.exercises)
        .selectinload(StrengthExercise.exercise)
        .selectinload(Exercise.metadata_info),
    )


def rebuild_history(db: Session, rename: bool = True) -> Dict[str, int]:
    """Re-applies naming + warm-up detection to all stored history (idempotent)."""
    return migrate_data_v1(db, rename=rename)


def migrate_data_v1(db: Session, rename: bool = True) -> Dict[str, int]:
    """
    - Muscle groups Spanish -> English (Pecho -> Chest ...)
    - Keep raw Garmin names in original_name, give activities clean English names + split
    - Detect warm-up sets on all history and recompute aggregates
    """
    from ..workouts.naming import resolve_activity_naming
    from ..workouts.sets import (
        apply_auto_warmups,
        recompute_exercise_aggregates,
        recompute_workout_aggregates,
    )

    stats = {"groups": 0, "renamed": 0, "warmup_sets": 0, "workouts": 0}

    for meta in db.query(ExerciseMetadata).all():
        mapped = MUSCLE_GROUP_MAP.get((meta.muscle_group or "").strip().lower())
        if mapped and mapped != meta.muscle_group:
            meta.muscle_group = mapped
            stats["groups"] += 1

    workouts = _eager_workouts(db).all()  # loads everything in a handful of queries
    by_activity = {w.activity_id: w for w in workouts}

    for act in (db.query(Activity).all() if rename else []):
        if not act.original_name:
            act.original_name = act.activity_name
        pairs = None
        workout = by_activity.get(act.id)
        if act.activity_type == "STRENGTH_TRAINING" and workout is not None:
            pairs = [
                (se.exercise.display_name, se.exercise.metadata_info.muscle_group if se.exercise.metadata_info else "Other")
                for se in workout.exercises
            ]
        name, split = resolve_activity_naming(act.original_name, act.activity_type, act.raw_type_key or "", pairs)
        if name != act.activity_name or split != act.workout_split:
            act.activity_name = name
            act.workout_split = split
            stats["renamed"] += 1

    for workout in workouts:
        for se in workout.exercises:
            stats["warmup_sets"] += apply_auto_warmups(se)
            recompute_exercise_aggregates(se)
        recompute_workout_aggregates(workout)
        stats["workouts"] += 1

    return stats


def migrate_data_v2(db: Session) -> Dict[str, int]:
    """
    v2: exercises that were logged under a stand-in Garmin name get their real name
    and muscle group (rules.DISPLAY_FIXES). Keys and history stay the same.
    """
    from ..workouts.rules import DISPLAY_FIXES

    renamed = regrouped = 0
    for ex in db.query(Exercise).filter(Exercise.name.in_(list(DISPLAY_FIXES))).all():
        display, group = DISPLAY_FIXES[ex.name]
        if ex.display_name != display:
            ex.display_name = display
            renamed += 1
        meta = ex.metadata_info
        if meta is not None and meta.muscle_group != group:
            meta.muscle_group = group
            regrouped += 1
    return {"renamed": renamed, "regrouped": regrouped}


def migrate_data_v3(db: Session) -> Dict[str, int]:
    """
    v3: pasted sessions titled "Carrera ..." (Spanish for "run") were saved as races, which made
    every leg day look like race week and kept cutting the loads. Re-infer their kind; runs the
    user marked as a race by hand (no pasted session) or titled as a real race stay as they are.
    """
    import json as _json

    from ..running.workout_text import kind_from_saved

    fixed = 0
    for row in db.query(PlannedRun).filter(PlannedRun.kind == "race", PlannedRun.workout_json.isnot(None)).all():
        try:
            workout = _json.loads(row.workout_json)
        except ValueError:
            continue
        kind = kind_from_saved(row.title, workout)
        if kind != row.kind:
            row.kind = kind
            fixed += 1
    return {"planned_runs_fixed": fixed}


def ensure_schema(engine: Engine, session_factory) -> None:
    Base.metadata.create_all(bind=engine)
    _add_missing_columns(engine)

    db: Session = session_factory()
    try:
        current = int(_get_meta(db, "data_version") or 0)
        if current < 1:
            stats = migrate_data_v1(db)
            _set_meta(db, "data_version", "1")
            db.commit()
            logger.info(f"Data migration v1 applied: {stats}")
            current = 1
        if current < 2:
            stats = migrate_data_v2(db)
            _set_meta(db, "data_version", "2")
            db.commit()
            logger.info(f"Data migration v2 applied: {stats}")
            current = 2
        if current < 3:
            stats = migrate_data_v3(db)
            _set_meta(db, "data_version", "3")
            db.commit()
            logger.info(f"Data migration v3 applied: {stats}")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
