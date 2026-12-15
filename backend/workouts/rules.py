"""
Exercise Rules & Disambiguation Engine
=======================================
Applies user-defined naming, anatomical categorization, and disambiguation rules
to Garmin Connect raw exercise keys.

Specific rules:
1. Weighted Standing Calf Raise -> 'Seated Calf Extension' (Pierna)
2. Weighted Standing Hip Abduction:
   - Weight >= 77 kg (~170 lbs) or on 'pierna' days -> 'Hip Adduction' (Pierna)
   - Weight < 77 kg (< 170 lbs) and on 'gluteo' days -> 'Hip Abduction' (Pierna)
3. Cable Crossover -> 'Pec Deck' (Pecho)
4. Knee To Chest -> 'Knee To Chest' (Abdomen - NOT Pecho)
5. Dumbbell Flye / Fly -> 'Dumbbell Lateral Raise' (Hombro)
6. Kneeling Rear Flye:
   - In 'espalda' workouts (or heavy weight ~45kg) -> 'Reverse Pec Deck' (Espalda)
   - In 'hombro' workouts (or cable weight ~14-16kg) -> 'Face Pull' (Hombro)
7. Leg Press:
   - In 'gluteo' workouts -> 'Single-Leg Press' (Pierna)
   - In standard 'pierna' workouts -> 'Leg Press' (Pierna)
8. Weighted Standing Rear Leg Raise -> 'Glute Kickback' (Pierna)
9. Alternating Lateral Raise With Static Hold -> 'Cable Lateral Raise' (Hombro)
"""

from typing import Dict, Optional, Tuple

# Exercises that were logged on the watch with the closest name Esteban could find,
# and later corrected to Garmin's exact exercise (Oct 2026). BOTH the old and the new
# Garmin name map to the SAME internal key, so the history stays continuous.
# raw Garmin exerciseName -> (internal key, display name, muscle group)
CANONICAL: Dict[str, Tuple[str, str, str]] = {
    # back squat (Garmin's Spanish UI calls BARBELL_SIFF_SQUAT "Sentadilla con barra")
    # lat pulldown, normal grip (it was saved as the reverse-grip one)
    "REVERSE_GRIP_PULLDOWN": ("LAT_PULLDOWN", "Lat Pulldown", "Back"),
    "LAT_PULLDOWN": ("LAT_PULLDOWN", "Lat Pulldown", "Back"),
    "BARBELL_SIFF_SQUAT": ("BARBELL_SIFF_SQUAT", "Barbell Back Squat", "Legs"),
    "BARBELL_BACK_SQUAT": ("BARBELL_SIFF_SQUAT", "Barbell Back Squat", "Legs"),
    # hip thrust on a bench
    "GLUTE_BRIDGE": ("GLUTE_BRIDGE", "Barbell Hip Thrust", "Legs"),
    "BARBELL_HIP_THRUST_WITH_BENCH": ("GLUTE_BRIDGE", "Barbell Hip Thrust", "Legs"),
    "BARBELL_HIP_THRUST_ON_FLOOR": ("GLUTE_BRIDGE", "Barbell Hip Thrust", "Legs"),
    # lateral squat holding a dumbbell, one side at a time
    "GOBLET_SQUAT": ("GOBLET_SQUAT", "Dumbbell Side Lunge", "Legs"),
    "DUMBBELL_SIDE_LUNGE": ("GOBLET_SQUAT", "Dumbbell Side Lunge", "Legs"),
    "WEIGHTED_SIDE_LUNGE": ("GOBLET_SQUAT", "Dumbbell Side Lunge", "Legs"),
    # dumbbell lunges
    "DUMBBELL_SPLIT_SQUAT": ("DUMBBELL_SPLIT_SQUAT", "Dumbbell Lunge", "Legs"),
    "DUMBBELL_LUNGE": ("DUMBBELL_SPLIT_SQUAT", "Dumbbell Lunge", "Legs"),
    "WALKING_DUMBBELL_LUNGE": ("DUMBBELL_SPLIT_SQUAT", "Dumbbell Lunge", "Legs"),
    # box step-up with a dumbbell (Garmin's STEP_CLIMB is a core exercise)
    "STEP_CLIMB": ("STEP_CLIMB", "Dumbbell Step-up", "Legs"),
    "WEIGHTED_STEP_CLIMB": ("STEP_CLIMB", "Dumbbell Step-up", "Legs"),
    "DUMBBELL_STEP_UP": ("STEP_CLIMB", "Dumbbell Step-up", "Legs"),
    # single-arm cable lateral raise
    "ONE_ARM_CABLE_LATERAL_RAISE": ("CABLE_LATERAL_RAISE", "Cable Lateral Raise", "Shoulders"),
    # knee raise on the captain's chair (Garmin's KNEE_TO_CHEST is a TRX exercise)
    "KNEE_TO_CHEST": ("KNEE_TO_CHEST", "Captain's Chair Knee Raise", "Abs"),
    "HANGING_KNEE_RAISE": ("KNEE_TO_CHEST", "Captain's Chair Knee Raise", "Abs"),
    "WEIGHTED_HANGING_KNEE_RAISE": ("KNEE_TO_CHEST", "Captain's Chair Knee Raise", "Abs"),
    # seated calf raise machine
    "WEIGHTED_STANDING_CALF_RAISE": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    "STANDING_CALF_RAISE": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    "WEIGHTED_SEATED_CALF_RAISE": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    "SEATED_CALF_RAISE": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    "CALF_RAISES": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    "CALF_RAISE": ("SEATED_CALF_EXTENSION", "Seated Calf Raise", "Legs"),
    # hip adduction machine (before: logged as hip abduction and told apart by weight)
    "WEIGHTED_STANDING_ADDUCTION": ("HIP_ADDUCTION", "Hip Adduction", "Legs"),
    "STANDING_ADDUCTION": ("HIP_ADDUCTION", "Hip Adduction", "Legs"),
    # seated tibialis raise machine
    "SEATED_DUMBBELL_TOE_RAISE": ("SEATED_TIBIALIS_RAISE_MACHINE", "Seated Tibialis Raise machine", "Legs"),
    # exact Garmin names for exercises that used a stand-in before
    "FACE_PULL": ("FACE_PULL", "Face Pull", "Shoulders"),
    "DUMBBELL_LATERAL_RAISE": ("DUMBBELL_LATERAL_RAISE", "Dumbbell Lateral Raise", "Shoulders"),
    "V_GRIP_CABLE_ROW": ("V_GRIP_CABLE_ROW", "V Grip Cable Row", "Back"),
    "WEIGHTED_CRUNCH": ("WEIGHTED_CRUNCH", "Weighted Crunch", "Abs"),
}

# internal key -> (display name, muscle group): applied once to existing rows (data migration v2)
DISPLAY_FIXES: Dict[str, Tuple[str, str]] = {key: (disp, grp) for key, disp, grp in CANONICAL.values()}


def resolve_exercise_info(
    raw_name: str,
    raw_category: str = "",
    activity_name: str = "",
    best_weight_lb: float = 0.0,
    best_weight_kg: Optional[float] = None,
    **kwargs
) -> Tuple[str, str, str]:
    """
    Resolves raw Garmin exercise keys to:
    (clean_internal_key, user_display_name, target_muscle_group)
    """
    clean_raw = (raw_name or "UNKNOWN_EXERCISE").strip().upper()
    from .naming import _norm
    act_lower = _norm(activity_name)  # lowercase, accents stripped ("Glúteo" -> "gluteo")
    is_glute_day = "gluteo" in act_lower or "glute" in act_lower
    is_leg_day = ("pierna" in act_lower or "leg" in act_lower) and not is_glute_day

    if best_weight_kg is not None and not best_weight_lb:
        best_weight_lb = float(best_weight_kg) * 2.20462
    bw_lb = float(best_weight_lb or 0.0)

    if clean_raw in CANONICAL:
        return CANONICAL[clean_raw]

    # Rule 1: Calf Raise
    if clean_raw in ("WEIGHTED_STANDING_CALF_RAISE", "STANDING_CALF_RAISE"):
        return ("SEATED_CALF_EXTENSION", "Seated Calf Extension", "Legs")

    # Rule 2: Hip Abduction vs Adduction
    # User: "normalmente trabaje con mas de 190 lb en todo creo, filtra por eso, porque en abduction max hago 150 o 170"
    if clean_raw in ("WEIGHTED_STANDING_HIP_ABDUCTION", "STANDING_HIP_ABDUCTION", "HIP_ABDUCTION"):
        is_heavy_adduction = (bw_lb >= 170.0) or is_leg_day
        if is_heavy_adduction:
            return ("HIP_ADDUCTION", "Hip Adduction", "Legs")
        else:
            return ("HIP_ABDUCTION", "Hip Abduction", "Legs")

    if clean_raw in ("LEG_ADDUCTION", "WEIGHTED_SLIDING_HIP_ADDUCTION"):
        return ("HIP_ADDUCTION", "Hip Adduction", "Legs")

    # Rule 3: Cable Crossover -> Pec Deck
    if clean_raw in ("CABLE_CROSSOVER", "CROSSOVER"):
        return ("PEC_DECK", "Pec Deck", "Chest")

    # Rule 4: Knee To Chest -> Abs
    if clean_raw == "KNEE_TO_CHEST":
        return ("KNEE_TO_CHEST", "Knee To Chest", "Abs")

    # Rule 5: Dumbbell Flye -> Dumbbell Lateral Raise (Shoulders) & Incline Dumbbell Flye -> Reverse Pec Deck (Back)
    if clean_raw == "INCLINE_DUMBBELL_FLYE":
        return ("REVERSE_PEC_DECK", "Reverse Pec Deck", "Back")

    if clean_raw in ("DUMBBELL_FLYE", "DUMBBELL_FLY"):
        return ("DUMBBELL_LATERAL_RAISE", "Dumbbell Lateral Raise", "Shoulders")

    # Rule 6: Kneeling Rear Flye -> Reverse Pec Deck (Back) vs Face Pull (Shoulders)
    if clean_raw == "KNEELING_REAR_FLYE":
        if "hombro" in act_lower or "shoulder" in act_lower or "deltoid" in act_lower:
            return ("FACE_PULL", "Face Pull", "Shoulders")
        elif "espalda" in act_lower or "back" in act_lower:
            return ("REVERSE_PEC_DECK", "Reverse Pec Deck", "Back")
        else:
            # Fallback by weight: cable face pulls are ~30-35 lb, reverse pec deck is ~100 lb
            if bw_lb > 65.0:
                return ("REVERSE_PEC_DECK", "Reverse Pec Deck", "Back")
            else:
                return ("FACE_PULL", "Face Pull", "Shoulders")

    # Rule 7: Leg Press on Glute Day -> Single-Leg Press
    if clean_raw == "LEG_PRESS":
        if is_glute_day:
            return ("SINGLE_LEG_PRESS", "Single-Leg Press", "Legs")
        return ("LEG_PRESS", "Leg Press", "Legs")

    # Rule 8: Rear Leg Raise -> Glute Kickback
    if clean_raw in ("WEIGHTED_STANDING_REAR_LEG_RAISE", "STANDING_REAR_LEG_RAISE", "REAR_LEG_RAISE"):
        return ("GLUTE_KICKBACK", "Glute Kickback", "Legs")

    # Rule 9: Alternating Lateral Raise With Static Hold -> Cable Lateral Raise
    if clean_raw in ("ALTERNATING_LATERAL_RAISE_WITH_STATIC_HOLD", "STATIC_HOLD_LATERAL_RAISE"):
        return ("CABLE_LATERAL_RAISE", "Cable Lateral Raise", "Shoulders")

    # Rule 10: Calf Raises -> Seated Calf Extension
    if clean_raw in ("CALF_RAISES", "CALF_RAISE"):
        return ("SEATED_CALF_EXTENSION", "Seated Calf Extension", "Legs")

    # Rule 11: Banded Pull Ups -> Pull Up
    if clean_raw in ("BANDED_PULL_UPS", "BANDED_PULL_UP"):
        return ("PULL_UP", "Pull Up", "Back")

    # Rule 12: Seated Cable Row -> V Grip Cable Row
    if clean_raw in ("SEATED_CABLE_ROW", "CABLE_ROW"):
        return ("V_GRIP_CABLE_ROW", "V Grip Cable Row", "Back")

    # Rule 13: Sit Up -> Weighted Crunch
    if clean_raw in ("SIT_UP", "SIT_UPS"):
        return ("WEIGHTED_CRUNCH", "Weighted Crunch", "Abs")

    # Rule 14: Alternating Dumbbell Biceps Curl -> Standing Dumbbell Biceps Curl
    if clean_raw in ("ALTERNATING_DUMBBELL_BICEPS_CURL", "DUMBBELL_BICEPS_CURL"):
        return ("STANDING_DUMBBELL_BICEPS_CURL", "Standing Dumbbell Biceps Curl", "Biceps")

    # Rule 15: Ankle Dorsiflexion With Band -> Seated Tibialis Raise Machine
    if clean_raw in ("ANKLE_DORSIFLEXION_WITH_BAND", "ANKLE_DORSIFLEXION", "TIBIALIS_RAISE"):
        return ("SEATED_TIBIALIS_RAISE_MACHINE", "Seated Tibialis Raise machine", "Legs")

    # Standard / Default Inference
    display_title = clean_raw.replace("_", " ").title()

    # Default category mapping
    from .catalog import infer_muscle_group
    group = infer_muscle_group(clean_raw, raw_category)

    # Sanity checks on default groups
    if "KNEE_TO_CHEST" in clean_raw:
        group = "Abs"

    return (clean_raw, display_title, group)

