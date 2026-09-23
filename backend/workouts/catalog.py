"""
Exercise Catalog and Muscle Group Categorization
================================================
Maps Garmin exercise names and categories to the 8 customizable muscle groups:
Pecho, Espalda, Pierna, Bíceps, Tríceps, Hombro, Abdomen, Otros.
"""

from typing import Dict, Optional, Tuple
from sqlalchemy.orm import Session
from ..database.models import Exercise, ExerciseMetadata

DEFAULT_MUSCLE_GROUPS = [
    "Chest",
    "Back",
    "Legs",
    "Biceps",
    "Triceps",
    "Shoulders",
    "Abs",
    "Other",
]

# Keywords heuristic to infer initial muscle group from Garmin's exercise or category name
KEYWORD_MAPPING = {
    "Chest": ["BENCH_PRESS", "CHEST", "FLY", "PUSH_UP", "PEC", "DIP"],
    "Back": ["ROW", "PULL_UP", "LATPULL", "LAT_PULLDOWN", "DEADLIFT", "BACK", "SHRUG", "PULLDOWN"],
    "Legs": ["SQUAT", "LUNGE", "CALF", "LEG", "HAMSTRING", "GLUTE", "STEP_UP", "HIP"],
    "Biceps": ["BICEP", "CURL"],
    "Triceps": ["TRICEP", "PUSHDOWN", "SKULL_CRUSHER", "KICKBACK", "EXTENSION"],
    "Shoulders": ["SHOULDER", "OVERHEAD", "MILITARY", "DELTOID", "LATERAL_RAISE", "FRONT_RAISE", "UPRIGHT_ROW"],
    "Abs": ["CRUNCH", "PLANK", "SIT_UP", "AB", "CORE", "DEADBUG", "TWIST"],
}


def infer_muscle_group(name: str, category: str = "") -> str:
    target = f"{name} {category}".upper()
    
    # Specific priorities: curls are biceps unless triceps is explicitly mentioned
    if "TRICEP" in target:
        return "Triceps"
    if "BICEP" in target or ("CURL" in target and "LEG" not in target and "HAMSTRING" not in target):
        return "Biceps"
    
    for group, keywords in KEYWORD_MAPPING.items():
        for kw in keywords:
            if kw in target:
                return group
    return "Other"


def get_or_create_exercise(
    db: Session,
    raw_name: str,
    raw_category: str = "",
    display_name: Optional[str] = None,
    muscle_group: Optional[str] = None,
) -> Exercise:
    """
    Finds or creates an exercise in the master catalog and sets its default
    exercise_metadata muscle group.
    """
    clean_name = raw_name.strip() if raw_name else "UNKNOWN_EXERCISE"
    exercise = db.query(Exercise).filter(Exercise.name == clean_name).first()

    if not exercise:
        if not display_name:
            display_name = clean_name.replace("_", " ").title()

        clean_cat = raw_category.strip() if raw_category else "OTHER"
        exercise = Exercise(
            name=clean_name,
            display_name=display_name,
            default_category=clean_cat
        )
        db.add(exercise)
        db.flush()

        inferred_group = muscle_group or infer_muscle_group(clean_name, clean_cat)
        meta = ExerciseMetadata(
            exercise_id=exercise.id,
            muscle_group=inferred_group,
            notes=None
        )
        db.add(meta)
        db.commit()
        db.refresh(exercise)
    else:
        # Update display_name and muscle group if explicit override provided
        if display_name and exercise.display_name != display_name:
            exercise.display_name = display_name
        if muscle_group:
            meta = db.query(ExerciseMetadata).filter(ExerciseMetadata.exercise_id == exercise.id).first()
            if meta and meta.muscle_group != muscle_group and not meta.notes:
                meta.muscle_group = muscle_group
        db.commit()

    return exercise

